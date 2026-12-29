use std::collections::{HashMap, HashSet};

use axum::http::HeaderMap;
use percent_encoding::percent_decode_str;
use serde_json::Value;
use sqlx::{PgPool, Row};

use crate::PLUGIN_ID;
use crate::error::PluginError;

pub const ACTION_AGENT_CHAT: &str = "agent.chat";
pub const ACTION_AGENT_RUN: &str = "agent.run";
pub const ACTION_PLUGIN_MANAGE: &str = "platform.plugin_manage";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CallerUser {
    pub id: i64,
    pub username: String,
    pub first_name: String,
    pub platform_role: String,
    pub is_superuser: bool,
    pub avatar_file: String,
}

impl CallerUser {
    pub fn is_owner(&self) -> bool {
        self.is_superuser
            || matches!(
                self.platform_role.trim().to_ascii_uppercase().as_str(),
                "OWNER" | "SUPER_ADMIN"
            )
    }

    pub fn can_manage_plugins(&self) -> bool {
        self.is_owner()
    }
}

#[derive(Debug, Clone, Default)]
pub struct PluginActionRule {
    pub allowed_roles: Vec<String>,
    pub allowed_user_ids: HashSet<i64>,
}

impl PluginActionRule {
    pub fn is_configured(&self) -> bool {
        !self.allowed_roles.is_empty() || !self.allowed_user_ids.is_empty()
    }
}

#[derive(Debug, Clone, Default)]
pub struct PluginAccessPolicy {
    pub allowed_roles: Vec<String>,
    pub allowed_user_ids: HashSet<i64>,
    pub action_permissions: HashMap<String, PluginActionRule>,
}

pub fn decode_header_value(raw: &str) -> String {
    percent_decode_str(raw.trim())
        .decode_utf8_lossy()
        .into_owned()
}

pub fn constant_time_equal(left: &[u8], right: &[u8]) -> bool {
    if left.len() != right.len() {
        return false;
    }
    let mut difference = 0u8;
    for (&left_byte, &right_byte) in left.iter().zip(right.iter()) {
        difference |= left_byte ^ right_byte;
    }
    difference == 0
}

pub fn verify_internal_token(headers: &HeaderMap, expected: &str) -> Result<(), PluginError> {
    let trimmed_expected = expected.trim();
    if trimmed_expected.is_empty() {
        return Err(PluginError::unauthorized(
            "未配置插件内部鉴权令牌，拒绝访问内部接口。",
        ));
    }
    let provided = headers
        .get("x-tasknexus-plugin-token")
        .and_then(|value| value.to_str().ok())
        .map(str::trim)
        .unwrap_or("");
    if provided.is_empty() || !constant_time_equal(provided.as_bytes(), trimmed_expected.as_bytes())
    {
        return Err(PluginError::unauthorized("无效的插件内部鉴权令牌。"));
    }
    Ok(())
}

pub fn verify_proxy_token_if_configured(
    headers: &HeaderMap,
    expected: &str,
) -> Result<(), PluginError> {
    if expected.trim().is_empty() {
        return Ok(());
    }
    verify_internal_token(headers, expected)
}

pub fn extract_header_user_id(headers: &HeaderMap) -> Option<i64> {
    headers
        .get("x-tasknexus-user-id")
        .and_then(|value| value.to_str().ok())
        .and_then(|text| text.trim().parse::<i64>().ok())
        .filter(|user_id| *user_id > 0)
}

pub fn extract_header_username(headers: &HeaderMap) -> String {
    headers
        .get("x-tasknexus-username")
        .and_then(|value| value.to_str().ok())
        .map(decode_header_value)
        .unwrap_or_default()
}

pub fn extract_header_role(headers: &HeaderMap) -> String {
    headers
        .get("x-tasknexus-role")
        .or_else(|| headers.get("x-tasknexus-platform-role"))
        .and_then(|value| value.to_str().ok())
        .map(decode_header_value)
        .map(|role| role.trim().to_ascii_uppercase())
        .unwrap_or_default()
}

pub fn require_pat_auth_header(headers: &HeaderMap) -> Result<(), PluginError> {
    let auth_type = headers
        .get("x-tasknexus-auth-type")
        .and_then(|value| value.to_str().ok())
        .map(str::trim)
        .unwrap_or("");
    if !auth_type.eq_ignore_ascii_case("pat") {
        return Err(PluginError::unauthorized(
            "该接口仅允许使用个人访问令牌（PAT）访问。",
        ));
    }
    Ok(())
}

pub fn role_rank(role: &str) -> u8 {
    match role.trim().to_ascii_uppercase().as_str() {
        "OWNER" | "SUPER_ADMIN" => 4,
        "MAINTAINER" | "ADMIN" => 3,
        "DEVELOPER" | "MEMBER" => 2,
        "REPORTER" => 1,
        _ => 0,
    }
}

pub fn default_action_role(action: &str) -> &'static str {
    match action {
        ACTION_AGENT_CHAT => "REPORTER",
        ACTION_AGENT_RUN => "DEVELOPER",
        ACTION_PLUGIN_MANAGE => "OWNER",
        _ => "OWNER",
    }
}

fn parse_role_list(value: &Value) -> Vec<String> {
    value
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(|role| role.trim().to_ascii_uppercase())
                .filter(|role| !role.is_empty())
                .collect()
        })
        .unwrap_or_default()
}

fn parse_user_id_set(value: &Value) -> HashSet<i64> {
    value
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|entry| {
                    entry.as_i64().or_else(|| {
                        entry
                            .as_str()
                            .and_then(|text| text.trim().parse::<i64>().ok())
                    })
                })
                .filter(|user_id| *user_id > 0)
                .collect()
        })
        .unwrap_or_default()
}

pub fn parse_access_policy(
    allowed_roles: &Value,
    allowed_user_ids: &Value,
    action_permissions: &Value,
) -> PluginAccessPolicy {
    let mut rules = HashMap::new();
    if let Some(entries) = action_permissions.as_object() {
        for (action_key, rule_value) in entries {
            if let Some(rule_object) = rule_value.as_object() {
                let rule = PluginActionRule {
                    allowed_roles: rule_object
                        .get("allowed_roles")
                        .map(parse_role_list)
                        .unwrap_or_default(),
                    allowed_user_ids: rule_object
                        .get("allowed_user_ids")
                        .map(parse_user_id_set)
                        .unwrap_or_default(),
                };
                if rule.is_configured() {
                    rules.insert(action_key.trim().to_string(), rule);
                }
            }
        }
    }
    PluginAccessPolicy {
        allowed_roles: parse_role_list(allowed_roles),
        allowed_user_ids: parse_user_id_set(allowed_user_ids),
        action_permissions: rules,
    }
}

pub fn evaluate_plugin_manage_permission(
    caller: &CallerUser,
    matrix_override: Option<&str>,
) -> Result<(), PluginError> {
    if caller.can_manage_plugins() {
        return Ok(());
    }
    let required_role = matrix_override
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or("OWNER");
    if role_rank(&caller.platform_role) >= role_rank(required_role) {
        return Ok(());
    }
    Err(PluginError::forbidden("该操作需要平台插件管理权限。"))
}

pub fn evaluate_project_action_permission(
    caller: &CallerUser,
    effective_role: &str,
    action: &str,
    policy: &PluginAccessPolicy,
) -> Result<(), PluginError> {
    if caller.is_owner() {
        return Ok(());
    }
    let plugin_restricted =
        !policy.allowed_roles.is_empty() || !policy.allowed_user_ids.is_empty();
    if plugin_restricted {
        let user_allowed = policy.allowed_user_ids.contains(&caller.id);
        let role_allowed = policy
            .allowed_roles
            .iter()
            .any(|role| role.eq_ignore_ascii_case(&caller.platform_role));
        if !user_allowed && !role_allowed {
            return Err(PluginError::forbidden("当前用户无权访问 AI 插件。"));
        }
    }
    if let Some(action_rule) = policy.action_permissions.get(action) {
        if action_rule.is_configured() {
            let user_allowed = action_rule.allowed_user_ids.contains(&caller.id);
            let role_allowed = action_rule
                .allowed_roles
                .iter()
                .any(|role| role.eq_ignore_ascii_case(effective_role));
            if user_allowed || role_allowed {
                return Ok(());
            }
            return Err(PluginError::forbidden(format!("没有 {action} 权限。")));
        }
    }
    let required = default_action_role(action);
    if role_rank(effective_role) >= role_rank(required) {
        return Ok(());
    }
    Err(PluginError::forbidden(format!("没有 {action} 权限。")))
}

pub async fn load_user_by_id(
    pool: &PgPool,
    user_id: i64,
    decoded_header_username: Option<&str>,
) -> Result<CallerUser, PluginError> {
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
    let stored_username: String = row.try_get("username").unwrap_or_default();
    let username = decoded_header_username
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_string)
        .unwrap_or(stored_username);
    Ok(CallerUser {
        id: row.try_get("id").unwrap_or(user_id),
        username,
        first_name: row.try_get("first_name").unwrap_or_default(),
        platform_role: row
            .try_get::<String, _>("platform_role")
            .unwrap_or_else(|_| "REPORTER".to_string())
            .trim()
            .to_ascii_uppercase(),
        is_superuser: row.try_get("is_superuser").unwrap_or(false),
        avatar_file: row.try_get("avatar_file").unwrap_or_default(),
    })
}

pub async fn resolve_caller(
    pool: &PgPool,
    internal_token: &str,
    headers: &HeaderMap,
) -> Result<CallerUser, PluginError> {
    verify_proxy_token_if_configured(headers, internal_token)?;
    let user_id = extract_header_user_id(headers)
        .ok_or_else(|| PluginError::unauthorized("未认证或凭证无效。"))?;
    let header_username = extract_header_username(headers);
    load_user_by_id(pool, user_id, Some(&header_username)).await
}

pub async fn resolve_pat_caller(
    pool: &PgPool,
    internal_token: &str,
    headers: &HeaderMap,
) -> Result<CallerUser, PluginError> {
    verify_proxy_token_if_configured(headers, internal_token)?;
    require_pat_auth_header(headers)?;
    let user_id = extract_header_user_id(headers)
        .ok_or_else(|| PluginError::unauthorized("未认证或凭证无效。"))?;
    let header_username = extract_header_username(headers);
    load_user_by_id(pool, user_id, Some(&header_username)).await
}

pub async fn resolve_internal_caller(
    pool: &PgPool,
    headers: &HeaderMap,
    payload_user_id: Option<i64>,
) -> Result<CallerUser, PluginError> {
    if let Some(user_id) = payload_user_id.filter(|id| *id > 0) {
        return load_user_by_id(pool, user_id, None).await;
    }
    if let Some(user_id) = extract_header_user_id(headers) {
        let header_username = extract_header_username(headers);
        return load_user_by_id(pool, user_id, Some(&header_username)).await;
    }
    Err(PluginError::unauthorized("内部调用缺少有效用户标识。"))
}

pub async fn load_plugin_access_policy(pool: &PgPool) -> Result<PluginAccessPolicy, PluginError> {
    let row = sqlx::query(
        "SELECT allowed_roles, allowed_user_ids, action_permissions
         FROM public.plugin_system_installedplugin
         WHERE plugin_id = $1
         LIMIT 1",
    )
    .bind(PLUGIN_ID)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询 AI 插件访问策略失败：{error}")))?;
    match row {
        Some(record) => {
            let allowed_roles: Value = record
                .try_get("allowed_roles")
                .unwrap_or_else(|_| Value::Array(Vec::new()));
            let allowed_user_ids: Value = record
                .try_get("allowed_user_ids")
                .unwrap_or_else(|_| Value::Array(Vec::new()));
            let action_permissions: Value = record
                .try_get("action_permissions")
                .unwrap_or_else(|_| Value::Object(Default::default()));
            Ok(parse_access_policy(
                &allowed_roles,
                &allowed_user_ids,
                &action_permissions,
            ))
        }
        None => Ok(PluginAccessPolicy::default()),
    }
}

pub async fn load_plugin_manage_override(pool: &PgPool) -> Result<Option<String>, PluginError> {
    let config: Option<Value> = sqlx::query_scalar(
        "SELECT config FROM public.platform_config_platformconfig ORDER BY id ASC LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询平台权限矩阵失败：{error}")))?;
    let override_role = config
        .as_ref()
        .and_then(|value| value.pointer(&format!("/permission_matrix/{ACTION_PLUGIN_MANAGE}")))
        .and_then(Value::as_str)
        .map(|role| role.trim().to_ascii_uppercase())
        .filter(|role| !role.is_empty());
    Ok(override_role)
}

pub async fn require_plugin_manage(
    pool: &PgPool,
    caller: &CallerUser,
    action_label: &str,
) -> Result<(), PluginError> {
    if caller.can_manage_plugins() {
        return Ok(());
    }
    let matrix_override = load_plugin_manage_override(pool).await?;
    evaluate_plugin_manage_permission(caller, matrix_override.as_deref())
        .map_err(|_| PluginError::forbidden(format!("{action_label}需要插件管理权限。")))
}

pub async fn require_project_action(
    pool: &PgPool,
    caller: &CallerUser,
    project_id: i64,
    action: &str,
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
        "SELECT role FROM public.projects_projectmember
         WHERE project_id = $1 AND user_id = $2
         LIMIT 1",
    )
    .bind(project_id)
    .bind(caller.id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("校验项目权限失败：{error}")))?;

    let member_role = role.ok_or_else(|| PluginError::forbidden("没有项目访问权限。"))?;
    let policy = load_plugin_access_policy(pool).await?;
    evaluate_project_action_permission(caller, &member_role, action, &policy)?;
    Ok(name)
}
