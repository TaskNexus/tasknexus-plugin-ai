use chrono::{Duration, Utc};
use serde_json::{Value, json};
use sqlx::{PgPool, Row};

use crate::AiPluginState;
use crate::error::PluginError;
use crate::executor::{cancel_on_runner, cancel_run_by_id, finish_run_terminal};
use crate::pipeline::cancel_for_pipeline;

pub const HEARTBEAT_TIMEOUT_SECONDS: i64 = 90;
pub const QUEUED_TIMEOUT_SECONDS: i64 = 600;
pub const EVENT_RETENTION_HOURS: i64 = 24;

pub fn cleanup_provider_specs() -> Value {
    json!([
        {
            "key": "agent_runs",
            "name_zh": "历史 AI Agent 运行与事件流",
            "name_en": "Historical AI Agent Runs & Events",
            "description_zh": "清理超过保留天数的终态 AgentRun 及其关联事件流，释放数据库存储空间。",
            "description_en": "Delete terminal AgentRun records and cascaded AgentRunEvent streams past retention.",
            "default_enabled": true,
            "default_retention_days": 60,
            "min_retention_days": 7,
            "max_retention_days": 3650,
            "supports_keep_min": false,
            "guard_note_zh": "排队中、运行中以及关联活跃工作流人工确认节点的 AI 运行绝不会被清理。",
            "guard_note_en": "Queued, running, and active pipeline-node AgentRuns are never deleted."
        },
        {
            "key": "chat_sessions",
            "name_zh": "过期 AI 对话会话",
            "name_en": "Stale AI Chat Sessions",
            "description_zh": "默认关闭；开启后清理长期未更新的历史对话会话及消息记录。",
            "description_en": "Disabled by default; deletes inactive chat sessions and messages past retention.",
            "default_enabled": false,
            "default_retention_days": 180,
            "min_retention_days": 14,
            "max_retention_days": 3650,
            "supports_keep_min": false,
            "guard_note_zh": "包含活跃运行或关联活跃工作流节点的会话绝不会被清理。",
            "guard_note_en": "Sessions with active runs or active pipeline nodes are never deleted."
        }
    ])
}

pub async fn preview_cleanup(
    pool: &PgPool,
    provider_key: &str,
    retention_days: i64,
    max_items: i64,
) -> Result<Value, PluginError> {
    let clamped_days = retention_days.max(1);
    let clamped_limit = max_items.max(1);
    let cutoff = Utc::now() - Duration::days(clamped_days);

    match provider_key {
        "agent_runs" => {
            let skipped_count: i64 = sqlx::query_scalar(
                "SELECT COUNT(*)::bigint
                 FROM public.chat_agentrun r
                 WHERE r.status IN ('succeeded', 'failed', 'cancelled', 'timeout')
                   AND COALESCE(r.finished_at, r.created_at) < $1
                   AND r.id IN (
                       SELECT current_run_id FROM public.chat_pipelinenodesession
                       WHERE state IN ('RUNNING', 'WAITING_HUMAN') AND current_run_id IS NOT NULL
                   )",
            )
            .bind(cutoff)
            .fetch_one(pool)
            .await
            .map_err(|error| PluginError::internal(format!("预估受保护运行记录失败：{error}")))?;

            let candidate_ids: Vec<i64> = sqlx::query_scalar(
                "SELECT r.id::bigint
                 FROM public.chat_agentrun r
                 WHERE r.status IN ('succeeded', 'failed', 'cancelled', 'timeout')
                   AND COALESCE(r.finished_at, r.created_at) < $1
                   AND r.id NOT IN (
                       SELECT current_run_id FROM public.chat_pipelinenodesession
                       WHERE state IN ('RUNNING', 'WAITING_HUMAN') AND current_run_id IS NOT NULL
                   )
                 ORDER BY COALESCE(r.finished_at, r.created_at) ASC, r.id ASC
                 LIMIT $2",
            )
            .bind(cutoff)
            .bind(clamped_limit)
            .fetch_all(pool)
            .await
            .map_err(|error| PluginError::internal(format!("预估可清理运行记录失败：{error}")))?;

            let count = candidate_ids.len() as i64;
            Ok(json!({
                "provider_key": "agent_runs",
                "estimated_count": count,
                "deleted_count": count,
                "freed_bytes": 0,
                "skipped_count": skipped_count
            }))
        }
        "chat_sessions" => {
            let skipped_count: i64 = sqlx::query_scalar(
                "SELECT COUNT(*)::bigint
                 FROM public.chat_chatsession s
                 WHERE s.updated_at < $1
                   AND (
                       EXISTS (SELECT 1 FROM public.chat_agentrun r WHERE r.session_id = s.id AND r.status IN ('queued', 'running'))
                       OR EXISTS (SELECT 1 FROM public.chat_pipelinenodesession p WHERE p.session_id = s.id AND p.state IN ('RUNNING', 'WAITING_HUMAN'))
                   )",
            )
            .bind(cutoff)
            .fetch_one(pool)
            .await
            .map_err(|error| PluginError::internal(format!("预估受保护对话会话失败：{error}")))?;

            let candidate_ids: Vec<i64> = sqlx::query_scalar(
                "SELECT s.id::bigint
                 FROM public.chat_chatsession s
                 WHERE s.updated_at < $1
                   AND NOT EXISTS (SELECT 1 FROM public.chat_agentrun r WHERE r.session_id = s.id AND r.status IN ('queued', 'running'))
                   AND NOT EXISTS (SELECT 1 FROM public.chat_pipelinenodesession p WHERE p.session_id = s.id AND p.state IN ('RUNNING', 'WAITING_HUMAN'))
                 ORDER BY s.updated_at ASC, s.id ASC
                 LIMIT $2",
            )
            .bind(cutoff)
            .bind(clamped_limit)
            .fetch_all(pool)
            .await
            .map_err(|error| PluginError::internal(format!("预估可清理对话会话失败：{error}")))?;

            let count = candidate_ids.len() as i64;
            Ok(json!({
                "provider_key": "chat_sessions",
                "estimated_count": count,
                "deleted_count": count,
                "freed_bytes": 0,
                "skipped_count": skipped_count
            }))
        }
        other => Err(PluginError::bad_request(format!(
            "不支持的数据清理提供器：{other}。"
        ))),
    }
}

pub async fn execute_cleanup(
    pool: &PgPool,
    provider_key: &str,
    retention_days: i64,
    batch_size: i64,
    max_items: i64,
) -> Result<Value, PluginError> {
    let clamped_days = retention_days.max(1);
    let clamped_batch = batch_size.max(1) as usize;
    let clamped_limit = max_items.max(1);
    let cutoff = Utc::now() - Duration::days(clamped_days);

    match provider_key {
        "agent_runs" => {
            let skipped_count: i64 = sqlx::query_scalar(
                "SELECT COUNT(*)::bigint
                 FROM public.chat_agentrun r
                 WHERE r.status IN ('succeeded', 'failed', 'cancelled', 'timeout')
                   AND COALESCE(r.finished_at, r.created_at) < $1
                   AND r.id IN (
                       SELECT current_run_id FROM public.chat_pipelinenodesession
                       WHERE state IN ('RUNNING', 'WAITING_HUMAN') AND current_run_id IS NOT NULL
                   )",
            )
            .bind(cutoff)
            .fetch_one(pool)
            .await
            .map_err(|error| PluginError::internal(format!("统计受保护运行记录失败：{error}")))?;

            let candidate_ids: Vec<i64> = sqlx::query_scalar(
                "SELECT r.id::bigint
                 FROM public.chat_agentrun r
                 WHERE r.status IN ('succeeded', 'failed', 'cancelled', 'timeout')
                   AND COALESCE(r.finished_at, r.created_at) < $1
                   AND r.id NOT IN (
                       SELECT current_run_id FROM public.chat_pipelinenodesession
                       WHERE state IN ('RUNNING', 'WAITING_HUMAN') AND current_run_id IS NOT NULL
                   )
                 ORDER BY COALESCE(r.finished_at, r.created_at) ASC, r.id ASC
                 LIMIT $2",
            )
            .bind(cutoff)
            .bind(clamped_limit)
            .fetch_all(pool)
            .await
            .map_err(|error| PluginError::internal(format!("查询待清理运行记录失败：{error}")))?;

            let mut deleted_count = 0i64;
            for chunk in candidate_ids.chunks(clamped_batch) {
                let mut transaction = pool
                    .begin()
                    .await
                    .map_err(|error| PluginError::internal(format!("开启运行清理事务失败：{error}")))?;
                sqlx::query(
                    "UPDATE public.chat_pipelinenodesession
                     SET current_run_id = NULL
                     WHERE current_run_id = ANY($1)",
                )
                .bind(chunk)
                .execute(&mut *transaction)
                .await
                .map_err(|error| {
                    PluginError::internal(format!("解除流水线节点会话运行引用失败：{error}"))
                })?;
                let _ = sqlx::query("DELETE FROM public.chat_agentrunevent WHERE run_id = ANY($1)")
                    .bind(chunk)
                    .execute(&mut *transaction)
                    .await
                    .map_err(|error| PluginError::internal(format!("清理运行事件失败：{error}")))?;
                let result = sqlx::query("DELETE FROM public.chat_agentrun WHERE id = ANY($1)")
                    .bind(chunk)
                    .execute(&mut *transaction)
                    .await
                    .map_err(|error| PluginError::internal(format!("清理运行记录失败：{error}")))?;
                transaction
                    .commit()
                    .await
                    .map_err(|error| PluginError::internal(format!("提交运行清理事务失败：{error}")))?;
                deleted_count += result.rows_affected() as i64;
            }
            Ok(json!({
                "provider_key": "agent_runs",
                "deleted_count": deleted_count,
                "freed_bytes": 0,
                "skipped_count": skipped_count
            }))
        }
        "chat_sessions" => {
            let skipped_count: i64 = sqlx::query_scalar(
                "SELECT COUNT(*)::bigint
                 FROM public.chat_chatsession s
                 WHERE s.updated_at < $1
                   AND (
                       EXISTS (SELECT 1 FROM public.chat_agentrun r WHERE r.session_id = s.id AND r.status IN ('queued', 'running'))
                       OR EXISTS (SELECT 1 FROM public.chat_pipelinenodesession p WHERE p.session_id = s.id AND p.state IN ('RUNNING', 'WAITING_HUMAN'))
                   )",
            )
            .bind(cutoff)
            .fetch_one(pool)
            .await
            .map_err(|error| PluginError::internal(format!("统计受保护对话会话失败：{error}")))?;

            let candidate_ids: Vec<i64> = sqlx::query_scalar(
                "SELECT s.id::bigint
                 FROM public.chat_chatsession s
                 WHERE s.updated_at < $1
                   AND NOT EXISTS (SELECT 1 FROM public.chat_agentrun r WHERE r.session_id = s.id AND r.status IN ('queued', 'running'))
                   AND NOT EXISTS (SELECT 1 FROM public.chat_pipelinenodesession p WHERE p.session_id = s.id AND p.state IN ('RUNNING', 'WAITING_HUMAN'))
                 ORDER BY s.updated_at ASC, s.id ASC
                 LIMIT $2",
            )
            .bind(cutoff)
            .bind(clamped_limit)
            .fetch_all(pool)
            .await
            .map_err(|error| PluginError::internal(format!("查询待清理对话会话失败：{error}")))?;

            let mut deleted_count = 0i64;
            for chunk in candidate_ids.chunks(clamped_batch) {
                let mut transaction = pool
                    .begin()
                    .await
                    .map_err(|error| PluginError::internal(format!("开启会话清理事务失败：{error}")))?;
                let _ = sqlx::query(
                    "DELETE FROM public.chat_pipelinenodesession WHERE session_id = ANY($1)",
                )
                .bind(chunk)
                .execute(&mut *transaction)
                .await
                .map_err(|error| PluginError::internal(format!("清理流水线会话失败：{error}")))?;
                let _ = sqlx::query(
                    "DELETE FROM public.chat_agentrunevent
                     WHERE run_id IN (SELECT id FROM public.chat_agentrun WHERE session_id = ANY($1))",
                )
                .bind(chunk)
                .execute(&mut *transaction)
                .await
                .map_err(|error| PluginError::internal(format!("清理会话运行事件失败：{error}")))?;
                let _ = sqlx::query("DELETE FROM public.chat_agentrun WHERE session_id = ANY($1)")
                    .bind(chunk)
                    .execute(&mut *transaction)
                    .await
                    .map_err(|error| PluginError::internal(format!("清理会话运行记录失败：{error}")))?;
                let _ =
                    sqlx::query("DELETE FROM public.chat_chatmessage WHERE session_id = ANY($1)")
                        .bind(chunk)
                        .execute(&mut *transaction)
                        .await
                        .map_err(|error| PluginError::internal(format!("清理会话消息失败：{error}")))?;
                let result = sqlx::query("DELETE FROM public.chat_chatsession WHERE id = ANY($1)")
                    .bind(chunk)
                    .execute(&mut *transaction)
                    .await
                    .map_err(|error| PluginError::internal(format!("清理对话会话失败：{error}")))?;
                transaction
                    .commit()
                    .await
                    .map_err(|error| PluginError::internal(format!("提交会话清理事务失败：{error}")))?;
                deleted_count += result.rows_affected() as i64;
            }
            Ok(json!({
                "provider_key": "chat_sessions",
                "deleted_count": deleted_count,
                "freed_bytes": 0,
                "skipped_count": skipped_count
            }))
        }
        other => Err(PluginError::bad_request(format!(
            "不支持的数据清理提供器：{other}。"
        ))),
    }
}

const FK_POLICY_SQL: &str = r#"
DO $$
DECLARE
    fk_record RECORD;
BEGIN
    FOR fk_record IN
        SELECT
            ns.nspname AS schema_name,
            cls.relname AS table_name,
            c.conname AS constraint_name,
            att.attname AS column_name,
            ref_cls.relname AS referenced_table_name,
            ref_att.attname AS referenced_column_name,
            c.condeferrable,
            c.condeferred
        FROM pg_constraint c
        JOIN pg_class cls ON cls.oid = c.conrelid
        JOIN pg_namespace ns ON ns.oid = cls.relnamespace
        JOIN pg_class ref_cls ON ref_cls.oid = c.confrelid
        JOIN pg_namespace ref_ns ON ref_ns.oid = ref_cls.relnamespace
        JOIN pg_attribute att ON att.attrelid = c.conrelid AND att.attnum = c.conkey[1]
        JOIN pg_attribute ref_att ON ref_att.attrelid = c.confrelid AND ref_att.attnum = c.confkey[1]
        WHERE c.contype = 'f'
          AND ns.nspname = 'public'
          AND ref_ns.nspname = 'public'
          AND c.confdeltype <> 'c'
          AND array_length(c.conkey, 1) = 1
          AND array_length(c.confkey, 1) = 1
          AND (cls.relname, att.attname, ref_cls.relname) IN (
              ('chat_chatsession', 'user_id', 'users_user'),
              ('chat_chatmessage', 'session_id', 'chat_chatsession'),
              ('chat_agentrun', 'session_id', 'chat_chatsession'),
              ('chat_agentrun', 'user_id', 'users_user'),
              ('chat_agentrunevent', 'run_id', 'chat_agentrun'),
              ('chat_pipelinenodesession', 'session_id', 'chat_chatsession')
          )
    LOOP
        EXECUTE format(
            'ALTER TABLE %I.%I DROP CONSTRAINT %I, ADD CONSTRAINT %I FOREIGN KEY (%I) REFERENCES public.%I(%I) ON DELETE CASCADE%s',
            fk_record.schema_name,
            fk_record.table_name,
            fk_record.constraint_name,
            fk_record.constraint_name,
            fk_record.column_name,
            fk_record.referenced_table_name,
            fk_record.referenced_column_name,
            CASE
                WHEN fk_record.condeferrable AND fk_record.condeferred THEN ' DEFERRABLE INITIALLY DEFERRED'
                WHEN fk_record.condeferrable THEN ' DEFERRABLE INITIALLY IMMEDIATE'
                ELSE ''
            END
        );
    END LOOP;

    FOR fk_record IN
        SELECT
            ns.nspname AS schema_name,
            cls.relname AS table_name,
            c.conname AS constraint_name,
            att.attname AS column_name,
            ref_cls.relname AS referenced_table_name,
            ref_att.attname AS referenced_column_name,
            c.condeferrable,
            c.condeferred
        FROM pg_constraint c
        JOIN pg_class cls ON cls.oid = c.conrelid
        JOIN pg_namespace ns ON ns.oid = cls.relnamespace
        JOIN pg_class ref_cls ON ref_cls.oid = c.confrelid
        JOIN pg_namespace ref_ns ON ref_ns.oid = ref_cls.relnamespace
        JOIN pg_attribute att ON att.attrelid = c.conrelid AND att.attnum = c.conkey[1]
        JOIN pg_attribute ref_att ON ref_att.attrelid = c.confrelid AND ref_att.attnum = c.confkey[1]
        WHERE c.contype = 'f'
          AND ns.nspname = 'public'
          AND ref_ns.nspname = 'public'
          AND c.confdeltype = 'a'
          AND array_length(c.conkey, 1) = 1
          AND array_length(c.confkey, 1) = 1
          AND NOT att.attnotnull
          AND (cls.relname, att.attname, ref_cls.relname) IN (
              ('chat_agentrun', 'user_message_id', 'chat_chatmessage'),
              ('chat_agentrun', 'assistant_message_id', 'chat_chatmessage'),
              ('chat_pipelinenodesession', 'current_run_id', 'chat_agentrun'),
              ('chat_pipelinenodesession', 'decided_by_id', 'users_user')
          )
    LOOP
        EXECUTE format(
            'ALTER TABLE %I.%I DROP CONSTRAINT %I, ADD CONSTRAINT %I FOREIGN KEY (%I) REFERENCES public.%I(%I) ON DELETE SET NULL%s',
            fk_record.schema_name,
            fk_record.table_name,
            fk_record.constraint_name,
            fk_record.constraint_name,
            fk_record.column_name,
            fk_record.referenced_table_name,
            fk_record.referenced_column_name,
            CASE
                WHEN fk_record.condeferrable AND fk_record.condeferred THEN ' DEFERRABLE INITIALLY DEFERRED'
                WHEN fk_record.condeferrable THEN ' DEFERRABLE INITIALLY IMMEDIATE'
                ELSE ''
            END
        );
    END LOOP;
END $$;
"#;

pub async fn ensure_fk_on_delete_policies(pool: &PgPool) -> Result<(), sqlx::Error> {
    sqlx::raw_sql(FK_POLICY_SQL).execute(pool).await?;
    Ok(())
}

pub async fn handle_task_deleted(
    pool: &PgPool,
    task_id: Option<i64>,
    pipeline_id: &str,
) -> Result<i64, PluginError> {
    let clean_pipeline = pipeline_id.trim();
    if task_id.is_none() && clean_pipeline.is_empty() {
        return Ok(0);
    }
    let rows = sqlx::query(
        "SELECT p.id::bigint AS id, p.session_id::bigint AS session_id, s.source
         FROM public.chat_pipelinenodesession p
         JOIN public.chat_chatsession s ON s.id = p.session_id
         WHERE p.state NOT IN ('RUNNING', 'WAITING_HUMAN')
           AND (
               ($1::int4 IS NOT NULL AND p.task_id = $1)
               OR ($2 <> '' AND p.root_pipeline_id = $2)
           )",
    )
    .bind(task_id.map(|id| id as i32))
    .bind(clean_pipeline)
    .fetch_all(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询待删除任务关联的 AI 会话失败：{error}")))?;

    if rows.is_empty() {
        return Ok(0);
    }
    let node_session_ids: Vec<i64> = rows
        .iter()
        .map(|row| row.try_get::<i64, _>("id").unwrap_or_default())
        .collect();
    let pipeline_chat_session_ids: Vec<i64> = rows
        .iter()
        .filter(|row| row.try_get::<String, _>("source").ok().as_deref() == Some("pipeline"))
        .map(|row| row.try_get::<i64, _>("session_id").unwrap_or_default())
        .collect();

    let mut transaction = pool
        .begin()
        .await
        .map_err(|error| PluginError::internal(format!("开启任务级联清理事务失败：{error}")))?;
    let _ = sqlx::query("DELETE FROM public.chat_pipelinenodesession WHERE id = ANY($1)")
        .bind(&node_session_ids)
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("删除流水线 AI 节点会话失败：{error}")))?;

    if !pipeline_chat_session_ids.is_empty() {
        let _ = sqlx::query(
            "DELETE FROM public.chat_agentrunevent
             WHERE run_id IN (SELECT id FROM public.chat_agentrun WHERE session_id = ANY($1))",
        )
        .bind(&pipeline_chat_session_ids)
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("删除流水线运行事件失败：{error}")))?;
        let _ = sqlx::query("DELETE FROM public.chat_agentrun WHERE session_id = ANY($1)")
            .bind(&pipeline_chat_session_ids)
            .execute(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("删除流水线运行记录失败：{error}")))?;
        let _ = sqlx::query("DELETE FROM public.chat_chatmessage WHERE session_id = ANY($1)")
            .bind(&pipeline_chat_session_ids)
            .execute(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("删除流水线会话消息失败：{error}")))?;
        let _ = sqlx::query(
            "DELETE FROM public.chat_chatsession WHERE id = ANY($1) AND source = 'pipeline'",
        )
        .bind(&pipeline_chat_session_ids)
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("删除流水线对话会话失败：{error}")))?;
    }

    transaction
        .commit()
        .await
        .map_err(|error| PluginError::internal(format!("提交任务级联清理事务失败：{error}")))?;
    Ok(node_session_ids.len() as i64)
}

pub async fn handle_task_terminal(
    state: &AiPluginState,
    task_id: Option<i64>,
    pipeline_id: &str,
    final_status: &str,
) -> Result<Value, PluginError> {
    let upper_status = final_status.trim().to_ascii_uppercase();
    if !matches!(upper_status.as_str(), "REVOKED" | "FAILED") {
        return Ok(json!({ "ok": true, "cancelled_sessions": 0, "cancelled_runs": 0 }));
    }
    let mut resolved_pipeline = pipeline_id.trim().to_string();
    if resolved_pipeline.is_empty() {
        if let Some(id) = task_id {
            resolved_pipeline = sqlx::query_scalar::<_, String>(
                "SELECT COALESCE(pipeline_id, '') FROM public.tasks_taskinstance WHERE id = $1 LIMIT 1",
            )
            .bind(id)
            .fetch_optional(&state.pool)
            .await
            .ok()
            .flatten()
            .unwrap_or_default();
        }
    }
    if resolved_pipeline.is_empty() {
        return Ok(json!({ "ok": true, "cancelled_sessions": 0, "cancelled_runs": 0 }));
    }

    let cancelled_sessions = cancel_for_pipeline(state, &resolved_pipeline).await?;
    let mut cancelled_runs = 0i64;
    if upper_status == "REVOKED" {
        let active_run_ids: Vec<i64> = sqlx::query_scalar(
            "SELECT id::bigint
             FROM public.chat_agentrun
             WHERE source = 'pipeline'
               AND status IN ('queued', 'running')
               AND caller_meta->>'pipeline_id' = $1",
        )
        .bind(&resolved_pipeline)
        .fetch_all(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询待取消的流水线运行失败：{error}")))?;
        for run_id in active_run_ids {
            if cancel_run_by_id(state, run_id).await?.is_some() {
                cancelled_runs += 1;
            }
        }
    }
    Ok(json!({
        "ok": true,
        "cancelled_sessions": cancelled_sessions,
        "cancelled_runs": cancelled_runs
    }))
}

pub async fn reap_orphan_runs(state: &AiPluginState) -> Result<Vec<i64>, PluginError> {
    let now = Utc::now();
    let stale_running_cutoff = now - Duration::seconds(HEARTBEAT_TIMEOUT_SECONDS);
    let stale_queued_cutoff = now - Duration::seconds(QUEUED_TIMEOUT_SECONDS);
    let mut reaped = Vec::new();

    let stale_running: Vec<i64> = sqlx::query_scalar(
        "SELECT id::bigint
         FROM public.chat_agentrun
         WHERE status = 'running' AND heartbeat_at < $1",
    )
    .bind(stale_running_cutoff)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询心跳超时运行记录失败：{error}")))?;

    for run_id in stale_running {
        if finish_run_terminal(
            state,
            run_id,
            "failed",
            "执行节点丢失（worker_lost），运行已终止。",
            None,
        )
        .await?
        {
            cancel_on_runner(state, run_id).await;
            reaped.push(run_id);
        }
    }

    let stale_queued: Vec<i64> = sqlx::query_scalar(
        "SELECT id::bigint
         FROM public.chat_agentrun
         WHERE status = 'queued' AND created_at < $1",
    )
    .bind(stale_queued_cutoff)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询排队超时运行记录失败：{error}")))?;

    for run_id in stale_queued {
        if finish_run_terminal(
            state,
            run_id,
            "failed",
            "排队超时，没有可用的执行节点。",
            None,
        )
        .await?
        {
            reaped.push(run_id);
        }
    }

    Ok(reaped)
}

pub async fn cleanup_old_events(pool: &PgPool) -> Result<i64, PluginError> {
    let cutoff = Utc::now() - Duration::hours(EVENT_RETENTION_HOURS);
    let result = sqlx::query(
        "DELETE FROM public.chat_agentrunevent
         WHERE run_id IN (
             SELECT id FROM public.chat_agentrun
             WHERE status IN ('succeeded', 'failed', 'cancelled', 'timeout')
               AND finished_at < $1
         )",
    )
    .bind(cutoff)
    .execute(pool)
    .await
    .map_err(|error| PluginError::internal(format!("清理过期运行事件失败：{error}")))?;
    Ok(result.rows_affected() as i64)
}
