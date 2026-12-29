use std::collections::{BTreeMap, HashSet};

use serde_json::{Map, Value, json};
use sqlx::PgPool;
use url::Url;

use crate::PLUGIN_ID;
use crate::error::PluginError;
use crate::providers::split_runtime_option_fields;

pub const DEFAULT_TIMEOUT_SECONDS: i64 = 1800;
pub const DEFAULT_MAX_TIMEOUT_SECONDS: i64 = 7200;
pub const DEFAULT_MAX_CONCURRENCY: i64 = 4;
pub const DEFAULT_MAX_RUNS_PER_USER: i64 = 2;
pub const DEFAULT_MAX_AUTOMATION_CONCURRENCY: i64 = 8;

pub const FORBIDDEN_ENV_KEYS: [&str; 19] = [
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TMP",
    "TEMP",
    "NODE_OPTIONS",
    "NODE_PATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "BASH_ENV",
    "ENV",
    "PROMPT_COMMAND",
    "IFS",
    "GIT_SSH_COMMAND",
    "_TN_LANDLOCK_CONFIG",
];

pub const FORBIDDEN_ENV_PREFIXES: [&str; 2] = ["LD_", "DYLD_"];

const BLOCKED_MCP_HOSTS: [&str; 3] = ["169.254.169.254", "metadata.google.internal", "metadata"];
const PROJECT_TOP_LEVEL_KEYS: [&str; 6] = [
    "inherit_global_agents",
    "bound_agent_ids",
    "default_agent_id",
    "execution_agent_ids",
    "agent_overrides",
    "allow_workspace_dangerous_mode",
];
const PROJECT_READONLY_KEYS: [&str; 2] = ["workspace_root", "max_timeout_seconds"];
const PROJECT_OVERRIDE_KEYS: [&str; 3] = ["default_model", "timeout_seconds", "default_options"];
const PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS: [&str; 5] = [
    "working_dir",
    "knowledge_dataset_ids",
    "knowledge_retrieval_mode",
    "credentials",
    "secret_env",
];
const LEGACY_AGENT_KEYS: [&str; 5] = [
    "working_dir",
    "home_dir",
    "runner",
    "credentials",
    "secret_env",
];
const DANGEROUS_OPTION_BOOL_KEYS: [&str; 4] = [
    "full_auto",
    "skip_permissions",
    "force",
    "trust_all_tools",
];
const DANGEROUS_OPTION_VALUES: [&str; 3] = ["bypassPermissions", "danger-full-access", "yolo"];

#[derive(Debug, Clone)]
pub struct ExecutionConfig {
    pub node_version: String,
    pub default_timeout_seconds: i64,
    pub max_timeout_seconds: i64,
    pub max_concurrency: i64,
    pub max_runs_per_user: i64,
    pub max_automation_concurrency: i64,
}

impl Default for ExecutionConfig {
    fn default() -> Self {
        Self {
            node_version: String::new(),
            default_timeout_seconds: DEFAULT_TIMEOUT_SECONDS,
            max_timeout_seconds: DEFAULT_MAX_TIMEOUT_SECONDS,
            max_concurrency: DEFAULT_MAX_CONCURRENCY,
            max_runs_per_user: DEFAULT_MAX_RUNS_PER_USER,
            max_automation_concurrency: DEFAULT_MAX_AUTOMATION_CONCURRENCY,
        }
    }
}

impl ExecutionConfig {
    pub fn to_json(&self) -> Value {
        json!({
            "node_version": self.node_version,
            "default_timeout_seconds": self.default_timeout_seconds,
            "max_timeout_seconds": self.max_timeout_seconds,
            "max_concurrency": self.max_concurrency,
            "max_runs_per_user": self.max_runs_per_user,
            "max_automation_concurrency": self.max_automation_concurrency
        })
    }
}

#[derive(Debug, Clone)]
pub struct ResolvedAgent {
    pub id: String,
    pub name: String,
    pub provider_key: String,
    pub metadata: Value,
    pub provider_enabled: bool,
    pub available: bool,
    pub unavailable_reason: String,
    pub executable: String,
    pub default_model: String,
    pub available_models: Vec<String>,
    pub timeout_seconds: i64,
    pub extra_args: Vec<String>,
    pub options: Map<String, Value>,
    pub env: BTreeMap<String, String>,
}

impl ResolvedAgent {
    pub fn runtime_default_options(&self) -> Map<String, Value> {
        let runtime_fields = split_runtime_option_fields(&self.metadata);
        let runtime_keys: HashSet<String> = runtime_fields
            .iter()
            .filter_map(|field| field.get("key").and_then(Value::as_str).map(str::to_string))
            .collect();
        let mut result = Map::new();
        for (option_key, option_value) in &self.options {
            if runtime_keys.contains(option_key) {
                result.insert(option_key.clone(), option_value.clone());
            }
        }
        result
    }

    pub fn resolve_model(&self, requested: &str) -> Result<String, PluginError> {
        let cleaned = validate_model_name(requested, "model")?;
        if cleaned.is_empty() {
            return Ok(self.default_model.clone());
        }
        let supports_override = self
            .metadata
            .get("supports_model_override")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if !supports_override {
            return Err(PluginError::bad_request(format!(
                "Agent {} 不支持指定模型。",
                self.name
            )));
        }
        if !self.available_models.is_empty() && !self.available_models.contains(&cleaned) {
            return Err(PluginError::bad_request(format!(
                "模型 {cleaned} 不在 Agent {} 允许的列表内。",
                self.name
            )));
        }
        Ok(cleaned)
    }
}

pub fn is_valid_agent_id(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return false;
    }
    let first = bytes[0];
    if !(first.is_ascii_lowercase() || first.is_ascii_digit()) {
        return false;
    }
    bytes
        .iter()
        .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || matches!(byte, b'_' | b'-'))
}

pub fn is_valid_source(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() || bytes.len() > 32 {
        return false;
    }
    let first = bytes[0];
    if !(first.is_ascii_lowercase() || first.is_ascii_digit()) {
        return false;
    }
    bytes
        .iter()
        .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || matches!(byte, b'_' | b'-'))
}

pub fn is_valid_version(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return false;
    }
    if !bytes[0].is_ascii_alphanumeric() {
        return false;
    }
    bytes.iter().all(|byte| {
        byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'+' | b'-')
    })
}

pub fn is_valid_mcp_server_name(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() || bytes.len() > 64 {
        return false;
    }
    bytes
        .iter()
        .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
}

pub fn is_valid_executable(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    bytes.iter().all(|byte| {
        byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b'/' | b'+' | b'-')
    })
}

pub fn is_valid_http_url(value: &str) -> bool {
    if !(value.starts_with("http://") || value.starts_with("https://")) {
        return false;
    }
    if value
        .chars()
        .any(|character| character.is_whitespace() || matches!(character, '\'' | '"' | '`' | '\0'))
    {
        return false;
    }
    Url::parse(value)
        .ok()
        .is_some_and(|parsed| parsed.host_str().is_some_and(|host| !host.is_empty()))
}

pub fn is_valid_env_key_syntax(value: &str) -> bool {
    let bytes = value.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    if !(bytes[0].is_ascii_uppercase() || bytes[0] == b'_') {
        return false;
    }
    bytes
        .iter()
        .all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit() || *byte == b'_')
}

pub fn validate_env_key(raw_key: &str, field_name: &str) -> Result<String, PluginError> {
    let cleaned = raw_key.trim();
    if !is_valid_env_key_syntax(cleaned) {
        return Err(PluginError::bad_request(format!(
            "{field_name} 的键 '{cleaned}' 只能包含大写字母、数字和下划线，且不能以数字开头。"
        )));
    }
    if FORBIDDEN_ENV_KEYS.contains(&cleaned)
        || FORBIDDEN_ENV_PREFIXES
            .iter()
            .any(|prefix| cleaned.starts_with(prefix))
    {
        return Err(PluginError::bad_request(format!(
            "{field_name} 不允许设置 {cleaned}。"
        )));
    }
    Ok(cleaned.to_string())
}

pub fn validate_model_name(raw_value: &str, field_name: &str) -> Result<String, PluginError> {
    let trimmed = raw_value.trim();
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    if trimmed.len() > 255
        || trimmed.starts_with('-')
        || trimmed
            .chars()
            .any(|character| matches!(character, '\r' | '\n' | '\0'))
    {
        return Err(PluginError::bad_request(format!(
            "{field_name} 不合法（不能以 '-' 开头，不能包含控制字符，长度不超过 255）。"
        )));
    }
    Ok(trimmed.to_string())
}

pub fn validate_mcp_servers(raw: Option<&Value>) -> Result<Vec<Value>, PluginError> {
    let Some(value) = raw else {
        return Ok(Vec::new());
    };
    if value.is_null() || value.as_str() == Some("") {
        return Ok(Vec::new());
    }
    let items = value
        .as_array()
        .ok_or_else(|| PluginError::bad_request("mcp_servers 必须是列表。"))?;
    if items.len() > 8 {
        return Err(PluginError::bad_request("单次运行最多挂载 8 个动态 MCP 服务。"));
    }
    let mut seen = HashSet::new();
    let mut result = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let object = item
            .as_object()
            .ok_or_else(|| PluginError::bad_request(format!("mcp_servers[{index}] 必须是对象。")))?;
        let name = object
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !is_valid_mcp_server_name(name) {
            return Err(PluginError::bad_request(format!(
                "mcp_servers[{index}].name 不合法（仅支持字母、数字、- 和 _，长度 1-64）。"
            )));
        }
        if !seen.insert(name.to_string()) {
            return Err(PluginError::bad_request(format!(
                "mcp_servers 名称重复：{name}。"
            )));
        }
        let transport = object
            .get("transport")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .unwrap_or("http");
        if transport != "http" {
            return Err(PluginError::bad_request(format!(
                "mcp_servers[{name}] 仅支持 http 传输模式。"
            )));
        }
        let url_text = object
            .get("url")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !is_valid_http_url(url_text) {
            return Err(PluginError::bad_request(format!(
                "mcp_servers[{name}].url 必须是合法的 http(s) 地址。"
            )));
        }
        let parsed = Url::parse(url_text).map_err(|_| {
            PluginError::bad_request(format!("mcp_servers[{name}].url 必须是合法的 http(s) 地址。"))
        })?;
        let host = parsed.host_str().unwrap_or("").trim().to_ascii_lowercase();
        if host.is_empty() || BLOCKED_MCP_HOSTS.contains(&host.as_str()) {
            return Err(PluginError::bad_request(format!(
                "mcp_servers[{name}].url 目标主机不被允许。"
            )));
        }
        let mut headers_map = Map::new();
        if let Some(raw_headers) = object.get("headers") {
            if !raw_headers.is_null() {
                let raw_object = raw_headers.as_object().ok_or_else(|| {
                    PluginError::bad_request(format!("mcp_servers[{name}].headers 必须是对象。"))
                })?;
                for (header_key, header_value) in raw_object {
                    let clean_key = header_key.trim();
                    let clean_value = match header_value {
                        Value::Null => String::new(),
                        Value::String(text) => text.clone(),
                        other => other.to_string(),
                    };
                    if clean_key.is_empty()
                        || clean_key
                            .chars()
                            .any(|character| matches!(character, '\r' | '\n' | '\0' | ':'))
                    {
                        return Err(PluginError::bad_request(format!(
                            "mcp_servers[{name}].headers 键名不合法。"
                        )));
                    }
                    if clean_value
                        .chars()
                        .any(|character| matches!(character, '\r' | '\n' | '\0'))
                    {
                        return Err(PluginError::bad_request(format!(
                            "mcp_servers[{name}].headers[{clean_key}] 不能包含控制字符。"
                        )));
                    }
                    headers_map.insert(clean_key.to_string(), Value::String(clean_value));
                }
            }
        }
        result.push(json!({
            "name": name,
            "transport": transport,
            "url": url_text,
            "headers": Value::Object(headers_map)
        }));
    }
    Ok(result)
}

pub fn validate_credentials(
    raw: Option<&Value>,
    provider_metadata: Option<&Value>,
    field_name: &str,
) -> Result<Map<String, Value>, PluginError> {
    let Some(value) = raw else {
        return Ok(Map::new());
    };
    if value.is_null() || value.as_str() == Some("") {
        return Ok(Map::new());
    }
    let object = value
        .as_object()
        .ok_or_else(|| PluginError::bad_request(format!("{field_name} 必须是对象。")))?;
    let non_secret_fields: Option<BTreeMap<String, &Value>> = provider_metadata.map(|metadata| {
        let mut fields = BTreeMap::new();
        if let Some(items) = metadata.get("credential_fields").and_then(Value::as_array) {
            for item in items {
                let key = item
                    .get("key")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let field_type = item.get("type").and_then(Value::as_str).unwrap_or("text");
                if !key.is_empty() && field_type != "secret" {
                    fields.insert(key.to_string(), item);
                }
            }
        }
        fields
    });

    let mut result = Map::new();
    for (raw_key, raw_value) in object {
        let key = validate_env_key(raw_key, field_name)?;
        let text = match raw_value {
            Value::Null => String::new(),
            Value::String(inner) => inner.trim().to_string(),
            other => other.to_string().trim().to_string(),
        };
        if text.is_empty() {
            continue;
        }
        if text
            .chars()
            .any(|character| matches!(character, '\0' | '\r' | '\n'))
        {
            return Err(PluginError::bad_request(format!(
                "{field_name}.{key} 不能包含控制字符。"
            )));
        }
        if let Some(allowed) = &non_secret_fields {
            let Some(definition) = allowed.get(&key) else {
                let allowed_list = if allowed.is_empty() {
                    "无".to_string()
                } else {
                    allowed.keys().cloned().collect::<Vec<_>>().join(", ")
                };
                return Err(PluginError::bad_request(format!(
                    "{field_name} 不允许设置 {key}（厂商只声明了 {allowed_list}）。"
                )));
            };
            let field_type = definition.get("type").and_then(Value::as_str).unwrap_or("text");
            if field_type == "url" && !is_valid_http_url(&text) {
                return Err(PluginError::bad_request(format!(
                    "{field_name}.{key} 必须是合法的 http(s) 地址。"
                )));
            }
            if field_type == "select" {
                let choices: Vec<String> = definition
                    .get("choices")
                    .and_then(Value::as_array)
                    .map(|items| {
                        items
                            .iter()
                            .filter_map(|choice| choice.get("value").and_then(Value::as_str))
                            .map(str::to_string)
                            .collect()
                    })
                    .unwrap_or_default();
                if !choices.contains(&text) {
                    return Err(PluginError::bad_request(format!(
                        "{field_name}.{key} 必须是 {} 之一。",
                        choices.join(", ")
                    )));
                }
            }
        }
        result.insert(key, Value::String(text));
    }
    Ok(result)
}

fn parse_bounded_int(
    value: Option<&Value>,
    field_name: &str,
    minimum: i64,
    maximum: i64,
    default_value: i64,
) -> Result<i64, PluginError> {
    let Some(raw) = value else {
        return Ok(default_value);
    };
    if raw.is_null() || raw.as_str() == Some("") {
        return Ok(default_value);
    }
    let parsed = if let Some(number) = raw.as_i64() {
        number
    } else if let Some(text) = raw.as_str() {
        text.trim()
            .parse::<i64>()
            .map_err(|_| PluginError::bad_request(format!("{field_name} 必须是整数。")))?
    } else {
        return Err(PluginError::bad_request(format!("{field_name} 必须是整数。")));
    };
    if parsed < minimum || parsed > maximum {
        return Err(PluginError::bad_request(format!(
            "{field_name} 必须在 {minimum} 到 {maximum} 之间。"
        )));
    }
    Ok(parsed)
}

fn parse_string_list(value: Option<&Value>, field_name: &str) -> Result<Vec<String>, PluginError> {
    let Some(raw) = value else {
        return Ok(Vec::new());
    };
    if raw.is_null() || raw.as_str() == Some("") {
        return Ok(Vec::new());
    }
    let items = raw
        .as_array()
        .ok_or_else(|| PluginError::bad_request(format!("{field_name} 必须是字符串列表。")))?;
    let mut result = Vec::with_capacity(items.len());
    for item in items {
        let text = match item {
            Value::String(inner) => inner.clone(),
            Value::Number(number) => number.to_string(),
            _ => {
                return Err(PluginError::bad_request(format!(
                    "{field_name} 必须是字符串列表。"
                )));
            }
        };
        if text.contains('\0') {
            return Err(PluginError::bad_request(format!(
                "{field_name} 不能包含空字符。"
            )));
        }
        result.push(text);
    }
    Ok(result)
}

pub fn normalize_execution(raw: Option<&Value>) -> Result<ExecutionConfig, PluginError> {
    let empty_map = Map::new();
    let map = raw.and_then(Value::as_object).unwrap_or(&empty_map);
    let node_version = map
        .get("node_version")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if !node_version.is_empty() && !is_valid_version(&node_version) {
        return Err(PluginError::bad_request(
            "execution.node_version 版本号格式无效。",
        ));
    }
    let max_timeout_seconds = parse_bounded_int(
        map.get("max_timeout_seconds"),
        "execution.max_timeout_seconds",
        60,
        86400,
        DEFAULT_MAX_TIMEOUT_SECONDS,
    )?;
    let default_timeout_seconds = parse_bounded_int(
        map.get("default_timeout_seconds"),
        "execution.default_timeout_seconds",
        30,
        max_timeout_seconds,
        DEFAULT_TIMEOUT_SECONDS.min(max_timeout_seconds),
    )?;
    let max_concurrency = parse_bounded_int(
        map.get("max_concurrency"),
        "execution.max_concurrency",
        1,
        256,
        DEFAULT_MAX_CONCURRENCY,
    )?;
    let max_runs_per_user = parse_bounded_int(
        map.get("max_runs_per_user"),
        "execution.max_runs_per_user",
        1,
        256,
        DEFAULT_MAX_RUNS_PER_USER,
    )?;
    let max_automation_concurrency = parse_bounded_int(
        map.get("max_automation_concurrency"),
        "execution.max_automation_concurrency",
        1,
        256,
        DEFAULT_MAX_AUTOMATION_CONCURRENCY,
    )?;
    Ok(ExecutionConfig {
        node_version,
        default_timeout_seconds,
        max_timeout_seconds,
        max_concurrency,
        max_runs_per_user,
        max_automation_concurrency,
    })
}

pub fn execution_config_from_global(global_config: &Value) -> ExecutionConfig {
    normalize_execution(global_config.get("execution")).unwrap_or_default()
}

pub fn validate_options_with_scopes(
    raw: Option<&Value>,
    provider_metadata: Option<&Value>,
    field_name: &str,
    allowed_scopes: &[&str],
) -> Result<Map<String, Value>, PluginError> {
    let Some(value) = raw else {
        return Ok(Map::new());
    };
    if value.is_null() || value.as_str() == Some("") {
        return Ok(Map::new());
    }
    let object = value
        .as_object()
        .ok_or_else(|| PluginError::bad_request(format!("{field_name} 必须是对象。")))?;
    let mut fields: BTreeMap<String, &Value> = BTreeMap::new();
    if let Some(items) = provider_metadata
        .and_then(|meta| meta.get("option_fields"))
        .and_then(Value::as_array)
    {
        for item in items {
            if let Some(key) = item.get("key").and_then(Value::as_str) {
                fields.insert(key.to_string(), item);
            }
        }
    }

    let mut result = Map::new();
    for (option_key, option_value) in object {
        if !(option_value.is_string()
            || option_value.is_number()
            || option_value.is_boolean()
            || option_value.is_null())
        {
            return Err(PluginError::bad_request(format!(
                "{field_name}.{option_key} 只能是字符串、数字或布尔值。"
            )));
        }
        let Some(metadata) = provider_metadata else {
            result.insert(option_key.clone(), option_value.clone());
            continue;
        };
        let _ = metadata;
        let Some(definition) = fields.get(option_key) else {
            return Err(PluginError::bad_request(format!(
                "{field_name} 包含未知选项 {option_key}。"
            )));
        };
        let scope = definition
            .get("scope")
            .and_then(Value::as_str)
            .unwrap_or("runtime");
        if !allowed_scopes.contains(&scope) {
            return Err(PluginError::bad_request(format!(
                "{field_name}.{option_key} 为通道级配置，仅可在全局配置中修改。"
            )));
        }
        let field_type = definition
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("string");
        let normalized_value = if field_type == "bool" {
            Value::Bool(is_truthy(option_value))
        } else if field_type == "select" {
            let choices: Vec<Value> = definition
                .get("choices")
                .and_then(Value::as_array)
                .map(|items| {
                    items
                        .iter()
                        .filter_map(|choice| choice.get("value").cloned())
                        .collect()
                })
                .unwrap_or_default();
            if !choices.contains(option_value) {
                let labels: Vec<String> = choices
                    .iter()
                    .map(|choice| {
                        choice
                            .as_str()
                            .map(str::to_string)
                            .unwrap_or_else(|| choice.to_string())
                    })
                    .collect();
                return Err(PluginError::bad_request(format!(
                    "{field_name}.{option_key} 必须是 {} 之一。",
                    labels.join(", ")
                )));
            }
            option_value.clone()
        } else if option_value.is_null() {
            Value::String(String::new())
        } else if let Some(text) = option_value.as_str() {
            Value::String(text.to_string())
        } else {
            Value::String(option_value.to_string())
        };
        result.insert(option_key.clone(), normalized_value);
    }
    Ok(result)
}

pub fn validate_runtime_options(
    raw: Option<&Value>,
    provider_metadata: Option<&Value>,
    field_name: &str,
) -> Result<Map<String, Value>, PluginError> {
    validate_options_with_scopes(raw, provider_metadata, field_name, &["runtime"])
}

pub fn is_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64().is_some_and(|amount| amount != 0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

pub fn find_dangerous_workspace_mode_reason(
    provider_metadata: Option<&Value>,
    execution_mode: &str,
    options: &Map<String, Value>,
) -> String {
    if execution_mode.trim() == "auto" {
        return "execution_mode=auto".to_string();
    }
    if let Some(fields) = provider_metadata
        .and_then(|meta| meta.get("option_fields"))
        .and_then(Value::as_array)
    {
        for field in fields {
            let key = field.get("key").and_then(Value::as_str).unwrap_or("");
            if key.is_empty() {
                continue;
            }
            let Some(option_value) = options.get(key) else {
                continue;
            };
            if field.get("dangerous").and_then(Value::as_bool) == Some(true)
                && is_truthy(option_value)
            {
                return format!("{key}={}", display_option_value(option_value));
            }
            if let Some(dangerous_values) = field.get("dangerous_values").and_then(Value::as_array)
            {
                if dangerous_values.contains(option_value) {
                    return format!("{key}={}", display_option_value(option_value));
                }
            }
        }
    }
    for (option_key, option_value) in options {
        if DANGEROUS_OPTION_BOOL_KEYS.contains(&option_key.as_str()) && is_truthy(option_value) {
            return format!("{option_key}={}", display_option_value(option_value));
        }
        if let Some(text) = option_value.as_str() {
            if DANGEROUS_OPTION_VALUES.contains(&text) {
                return format!("{option_key}={text}");
            }
        }
    }
    String::new()
}

fn display_option_value(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

pub fn normalize_agent_entry(
    raw: &Value,
    index: usize,
    max_timeout: i64,
    providers: &BTreeMap<String, Value>,
) -> Result<Value, PluginError> {
    let prefix = format!("agents[{index}]");
    let object = raw
        .as_object()
        .ok_or_else(|| PluginError::bad_request(format!("{prefix} 必须是对象。")))?;
    let agent_id = object
        .get("id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if !is_valid_agent_id(&agent_id) {
        return Err(PluginError::bad_request(format!(
            "{prefix}.id 只能包含小写字母、数字、- 和 _，长度 1-64。"
        )));
    }
    let provider_key = object
        .get("provider")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if provider_key.is_empty() {
        return Err(PluginError::bad_request(format!(
            "{prefix}.provider 不能为空。"
        )));
    }
    let metadata = providers.get(&provider_key);
    let executable = object
        .get("executable")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if !executable.is_empty() && !is_valid_executable(&executable) {
        return Err(PluginError::bad_request(format!(
            "{prefix}.executable 只能是命令名或绝对路径。"
        )));
    }
    let mut env_map = Map::new();
    if let Some(raw_env) = object.get("env") {
        if !raw_env.is_null() {
            let raw_object = raw_env
                .as_object()
                .ok_or_else(|| PluginError::bad_request(format!("{prefix}.env 必须是对象。")))?;
            for (raw_key, raw_value) in raw_object {
                let valid_key = validate_env_key(raw_key, &format!("{prefix}.env"))?;
                let text = match raw_value {
                    Value::String(inner) => inner.clone(),
                    Value::Null => String::new(),
                    other => other.to_string(),
                };
                env_map.insert(valid_key, Value::String(text));
            }
        }
    }
    let timeout_seconds = parse_bounded_int(
        object.get("timeout_seconds"),
        &format!("{prefix}.timeout_seconds"),
        0,
        max_timeout,
        0,
    )?;
    let raw_available = parse_string_list(
        object.get("available_models"),
        &format!("{prefix}.available_models"),
    )?;
    let mut available_models = Vec::new();
    for item in raw_available {
        let cleaned = validate_model_name(&item, &format!("{prefix}.available_models"))?;
        if !cleaned.is_empty() {
            available_models.push(cleaned);
        }
    }
    let mut default_model = validate_model_name(
        object
            .get("default_model")
            .and_then(Value::as_str)
            .unwrap_or(""),
        &format!("{prefix}.default_model"),
    )?;
    if let Some(meta) = metadata {
        if meta.get("supports_model_override").and_then(Value::as_bool) != Some(true) {
            available_models.clear();
            default_model.clear();
        }
    }
    if !available_models.is_empty()
        && !default_model.is_empty()
        && !available_models.contains(&default_model)
    {
        return Err(PluginError::bad_request(format!(
            "{prefix}.default_model 必须在 available_models 内。"
        )));
    }
    let extra_args = parse_string_list(object.get("extra_args"), &format!("{prefix}.extra_args"))?;
    let options = validate_options_with_scopes(
        object.get("options"),
        metadata,
        &format!("{prefix}.options"),
        &["agent", "runtime"],
    )?;
    let name = object
        .get("name")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or(&agent_id)
        .to_string();
    let enabled = object
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);

    Ok(json!({
        "id": agent_id,
        "name": name,
        "provider": provider_key,
        "enabled": enabled,
        "executable": executable,
        "default_model": default_model,
        "available_models": available_models,
        "timeout_seconds": timeout_seconds,
        "extra_args": extra_args,
        "env": Value::Object(env_map),
        "options": Value::Object(options)
    }))
}

pub fn normalize_global_config(
    raw: &Value,
    providers: &BTreeMap<String, Value>,
) -> Result<Value, PluginError> {
    let empty_map = Map::new();
    let raw_map = raw.as_object().unwrap_or(&empty_map);
    let execution = normalize_execution(raw_map.get("execution"))?;
    let mut agents = Vec::new();
    if let Some(raw_agents) = raw_map.get("agents") {
        if !raw_agents.is_null() {
            let items = raw_agents
                .as_array()
                .ok_or_else(|| PluginError::bad_request("agents 必须是列表。"))?;
            let mut seen = HashSet::new();
            for (index, raw_agent) in items.iter().enumerate() {
                let normalized =
                    normalize_agent_entry(raw_agent, index, execution.max_timeout_seconds, providers)?;
                let agent_id = normalized["id"].as_str().unwrap_or("").to_string();
                if !seen.insert(agent_id.clone()) {
                    return Err(PluginError::bad_request(format!(
                        "Agent ID {agent_id} 重复。"
                    )));
                }
                agents.push(normalized);
            }
        }
    }
    Ok(json!({
        "execution": execution.to_json(),
        "agents": agents
    }))
}

pub fn serialize_global_config(raw: &Value) -> Value {
    let execution = execution_config_from_global(raw);
    let mut agents = Vec::new();
    if let Some(raw_agents) = raw.get("agents").and_then(Value::as_array) {
        for raw_agent in raw_agents {
            let Some(mut map) = raw_agent.as_object().cloned() else {
                continue;
            };
            for legacy_key in LEGACY_AGENT_KEYS {
                map.remove(legacy_key);
            }
            agents.push(Value::Object(map));
        }
    }
    json!({
        "execution": execution.to_json(),
        "agents": agents
    })
}

pub fn normalize_execution_agent_ids(raw: Option<&Value>) -> Result<Vec<i64>, PluginError> {
    let Some(value) = raw else {
        return Ok(Vec::new());
    };
    if value.is_null() || value.as_str() == Some("") {
        return Ok(Vec::new());
    }
    let items = value
        .as_array()
        .ok_or_else(|| PluginError::bad_request("execution_agent_ids 必须是整数列表。"))?;
    let mut result = Vec::new();
    for item in items {
        let parsed = item
            .as_i64()
            .or_else(|| item.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
            .ok_or_else(|| {
                PluginError::bad_request("execution_agent_ids 的元素必须是正整数。")
            })?;
        if parsed <= 0 {
            return Err(PluginError::bad_request(
                "execution_agent_ids 的元素必须是正整数。",
            ));
        }
        if !result.contains(&parsed) {
            result.push(parsed);
        }
    }
    Ok(result)
}

pub fn normalize_project_config(
    raw: &Value,
    global_config: &Value,
    providers: &BTreeMap<String, Value>,
) -> Result<Value, PluginError> {
    let empty_map = Map::new();
    let raw_map = if raw.is_null() || raw.as_str() == Some("") {
        &empty_map
    } else {
        raw.as_object()
            .ok_or_else(|| PluginError::bad_request("项目 AI 配置必须是对象。"))?
    };

    let mut unknown_keys = Vec::new();
    for key in raw_map.keys() {
        if !PROJECT_READONLY_KEYS.contains(&key.as_str())
            && !PROJECT_TOP_LEVEL_KEYS.contains(&key.as_str())
        {
            unknown_keys.push(key.clone());
        }
    }
    if !unknown_keys.is_empty() {
        unknown_keys.sort();
        return Err(PluginError::bad_request(format!(
            "项目级不允许设置 {}。",
            unknown_keys.join(", ")
        )));
    }

    let execution = execution_config_from_global(global_config);
    let mut global_agents: BTreeMap<String, &Value> = BTreeMap::new();
    if let Some(items) = global_config.get("agents").and_then(Value::as_array) {
        for item in items {
            if let Some(id) = item.get("id").and_then(Value::as_str) {
                global_agents.insert(id.to_string(), item);
            }
        }
    }

    let mut bound_agent_ids = Vec::new();
    for agent_id in parse_string_list(raw_map.get("bound_agent_ids"), "bound_agent_ids")? {
        if !global_agents.contains_key(&agent_id) {
            return Err(PluginError::bad_request(format!(
                "Agent {agent_id} 不存在于全局配置。"
            )));
        }
        if !bound_agent_ids.contains(&agent_id) {
            bound_agent_ids.push(agent_id);
        }
    }

    let default_agent_id = raw_map
        .get("default_agent_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if !default_agent_id.is_empty() && !global_agents.contains_key(&default_agent_id) {
        return Err(PluginError::bad_request(format!(
            "默认 Agent {default_agent_id} 不存在于全局配置。"
        )));
    }

    let execution_agent_ids = normalize_execution_agent_ids(raw_map.get("execution_agent_ids"))?;

    let mut overrides = Map::new();
    if let Some(raw_overrides) = raw_map.get("agent_overrides") {
        if !raw_overrides.is_null() {
            let overrides_map = raw_overrides
                .as_object()
                .ok_or_else(|| PluginError::bad_request("agent_overrides 必须是对象。"))?;
            for (agent_id, raw_override) in overrides_map {
                let field_prefix = format!("agent_overrides.{agent_id}");
                let Some(global_agent) = global_agents.get(agent_id) else {
                    return Err(PluginError::bad_request(format!(
                        "Agent {agent_id} 不存在于全局配置。"
                    )));
                };
                let override_object = raw_override
                    .as_object()
                    .ok_or_else(|| PluginError::bad_request(format!("{field_prefix} 必须是对象。")))?;
                let mut forbidden = Vec::new();
                for key in override_object.keys() {
                    if !PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS.contains(&key.as_str())
                        && !PROJECT_OVERRIDE_KEYS.contains(&key.as_str())
                    {
                        forbidden.push(key.clone());
                    }
                }
                if !forbidden.is_empty() {
                    forbidden.sort();
                    return Err(PluginError::bad_request(format!(
                        "项目级不允许覆写 {}，这些只能在全局配置中设置。",
                        forbidden.join(", ")
                    )));
                }
                let mut normalized_override = Map::new();
                let default_model = validate_model_name(
                    override_object
                        .get("default_model")
                        .and_then(Value::as_str)
                        .unwrap_or(""),
                    &format!("{field_prefix}.default_model"),
                )?;
                if !default_model.is_empty() {
                    let available: Vec<String> = global_agent
                        .get("available_models")
                        .and_then(Value::as_array)
                        .map(|items| {
                            items
                                .iter()
                                .filter_map(Value::as_str)
                                .map(str::to_string)
                                .collect()
                        })
                        .unwrap_or_default();
                    if !available.is_empty() && !available.contains(&default_model) {
                        return Err(PluginError::bad_request(format!(
                            "{field_prefix}.default_model 必须在 {} 内。",
                            available.join(", ")
                        )));
                    }
                    normalized_override
                        .insert("default_model".to_string(), Value::String(default_model));
                }
                let timeout_seconds = parse_bounded_int(
                    override_object.get("timeout_seconds"),
                    &format!("{field_prefix}.timeout_seconds"),
                    0,
                    execution.max_timeout_seconds,
                    0,
                )?;
                if timeout_seconds > 0 {
                    normalized_override
                        .insert("timeout_seconds".to_string(), json!(timeout_seconds));
                }
                let provider_key = global_agent
                    .get("provider")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let metadata = providers.get(provider_key);
                if let Some(raw_default_options) = override_object.get("default_options") {
                    if !raw_default_options.is_null() && raw_default_options.as_str() != Some("") {
                        let validated = validate_runtime_options(
                            Some(raw_default_options),
                            metadata,
                            &format!("{field_prefix}.default_options"),
                        )?;
                        if !validated.is_empty() {
                            normalized_override
                                .insert("default_options".to_string(), Value::Object(validated));
                        }
                    }
                }
                if !normalized_override.is_empty() {
                    overrides.insert(agent_id.clone(), Value::Object(normalized_override));
                }
            }
        }
    }

    Ok(json!({
        "inherit_global_agents": raw_map
            .get("inherit_global_agents")
            .and_then(Value::as_bool)
            .unwrap_or(true),
        "bound_agent_ids": bound_agent_ids,
        "default_agent_id": default_agent_id,
        "execution_agent_ids": execution_agent_ids,
        "agent_overrides": Value::Object(overrides),
        "allow_workspace_dangerous_mode": raw_map
            .get("allow_workspace_dangerous_mode")
            .and_then(Value::as_bool)
            .unwrap_or(false)
    }))
}

pub fn serialize_project_config(raw: &Value, global_config: &Value) -> Value {
    let empty_map = Map::new();
    let config_map = raw.as_object().unwrap_or(&empty_map);
    let execution = execution_config_from_global(global_config);
    let mut overrides = Map::new();
    if let Some(raw_overrides) = config_map.get("agent_overrides").and_then(Value::as_object) {
        for (agent_id, raw_override) in raw_overrides {
            let Some(override_map) = raw_override.as_object() else {
                continue;
            };
            let mut cleaned = Map::new();
            for (key, value) in override_map {
                if !PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS.contains(&key.as_str()) {
                    cleaned.insert(key.clone(), value.clone());
                }
            }
            if !cleaned.is_empty() {
                overrides.insert(agent_id.clone(), Value::Object(cleaned));
            }
        }
    }
    let execution_agent_ids =
        normalize_execution_agent_ids(config_map.get("execution_agent_ids")).unwrap_or_default();
    let bound_agent_ids: Vec<Value> = config_map
        .get("bound_agent_ids")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    json!({
        "inherit_global_agents": config_map
            .get("inherit_global_agents")
            .and_then(Value::as_bool)
            .unwrap_or(true),
        "bound_agent_ids": bound_agent_ids,
        "default_agent_id": config_map
            .get("default_agent_id")
            .and_then(Value::as_str)
            .unwrap_or(""),
        "execution_agent_ids": execution_agent_ids,
        "agent_overrides": Value::Object(overrides),
        "allow_workspace_dangerous_mode": config_map
            .get("allow_workspace_dangerous_mode")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        "max_timeout_seconds": execution.max_timeout_seconds
    })
}

pub async fn load_global_ai_config(pool: &PgPool) -> Result<Value, PluginError> {
    let config: Option<Value> = sqlx::query_scalar(
        "SELECT config FROM public.plugin_system_pluginglobalconfig WHERE plugin_id = $1 LIMIT 1",
    )
    .bind(PLUGIN_ID)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询 AI 全局配置失败：{error}")))?;
    Ok(config.unwrap_or_else(|| json!({ "execution": {}, "agents": [] })))
}

pub async fn load_project_ai_config(pool: &PgPool, project_id: i64) -> Result<Value, PluginError> {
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

pub fn resolve_agent_full(
    raw_agent: &Value,
    project_config: &Value,
    execution: &ExecutionConfig,
    providers: &BTreeMap<String, Value>,
) -> Option<ResolvedAgent> {
    let object = raw_agent.as_object()?;
    let agent_id = object.get("id")?.as_str()?.trim().to_string();
    if agent_id.is_empty() {
        return None;
    }
    let name = object
        .get("name")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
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
        (false, format!("厂商插件 {provider_key} 未安装或未启用。"))
    } else {
        (true, String::new())
    };

    let metadata = provider_metadata
        .cloned()
        .unwrap_or_else(|| json!({ "display_name": provider_key }));
    let supports_model_override = metadata
        .get("supports_model_override")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    let runtime_option_fields = split_runtime_option_fields(&metadata);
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

    let available_models: Vec<String> = if supports_model_override {
        object
            .get("available_models")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect()
            })
            .unwrap_or_default()
    } else {
        Vec::new()
    };

    let raw_timeout = override_object
        .and_then(|entry| entry.get("timeout_seconds"))
        .and_then(Value::as_i64)
        .filter(|value| *value > 0)
        .or_else(|| {
            object
                .get("timeout_seconds")
                .and_then(Value::as_i64)
                .filter(|value| *value > 0)
        })
        .unwrap_or(execution.default_timeout_seconds);
    let timeout_seconds = raw_timeout.min(execution.max_timeout_seconds);

    let executable = object
        .get("executable")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .or_else(|| {
            metadata
                .get("default_executable")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|value| !value.is_empty())
        })
        .unwrap_or(&provider_key)
        .to_string();

    let extra_args: Vec<String> = object
        .get("extra_args")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default();

    let mut env = BTreeMap::new();
    if let Some(raw_env) = object.get("env").and_then(Value::as_object) {
        for (key, value) in raw_env {
            let text = match value {
                Value::String(inner) => inner.clone(),
                Value::Null => String::new(),
                other => other.to_string(),
            };
            env.insert(key.clone(), text);
        }
    }

    Some(ResolvedAgent {
        id: agent_id,
        name,
        provider_key,
        metadata,
        provider_enabled: provider_metadata.is_some(),
        available,
        unavailable_reason,
        executable,
        default_model,
        available_models,
        timeout_seconds,
        extra_args,
        options: merged_options,
        env,
    })
}

pub fn resolve_agent_public(
    raw_agent: &Value,
    project_config: &Value,
    providers: &BTreeMap<String, Value>,
) -> Option<Value> {
    let execution = ExecutionConfig::default();
    let resolved = resolve_agent_full(raw_agent, project_config, &execution, providers)?;
    let supports_model_override = resolved
        .metadata
        .get("supports_model_override")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let supports_native_session = resolved
        .metadata
        .get("supports_native_session")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let supports_dynamic_mcp = resolved
        .metadata
        .get("supports_dynamic_mcp")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let runtime_option_fields = split_runtime_option_fields(&resolved.metadata);
    let default_options = resolved.runtime_default_options();
    let provider_display_name = resolved
        .metadata
        .get("display_name")
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(&resolved.provider_key)
        .to_string();
    let icon = resolved
        .metadata
        .get("icon")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let supported_presets = resolved
        .metadata
        .get("supported_presets")
        .cloned()
        .unwrap_or_else(|| json!({}));

    Some(json!({
        "id": resolved.id,
        "name": resolved.name,
        "provider": resolved.provider_key,
        "provider_display_name": provider_display_name,
        "icon": icon,
        "available": resolved.available,
        "unavailable_reason": resolved.unavailable_reason,
        "default_model": resolved.default_model,
        "available_models": resolved.available_models,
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

pub fn resolve_global_agent(
    global_config: &Value,
    agent_id: &str,
    providers: &BTreeMap<String, Value>,
) -> Result<ResolvedAgent, PluginError> {
    let target_id = agent_id.trim();
    if target_id.is_empty() {
        return Err(PluginError::not_found("Agent ID 不能为空。"));
    }
    let execution = execution_config_from_global(global_config);
    let empty_project = json!({});
    if let Some(raw_agents) = global_config.get("agents").and_then(Value::as_array) {
        for raw_agent in raw_agents {
            if raw_agent.get("id").and_then(Value::as_str) == Some(target_id) {
                if let Some(resolved) =
                    resolve_agent_full(raw_agent, &empty_project, &execution, providers)
                {
                    return Ok(resolved);
                }
            }
        }
    }
    Err(PluginError::not_found(format!(
        "Agent {target_id} 不存在。"
    )))
}

pub fn resolve_project_agent(
    global_config: &Value,
    project_config: &Value,
    agent_id: &str,
    providers: &BTreeMap<String, Value>,
) -> Result<ResolvedAgent, PluginError> {
    let public_list = resolve_project_agent_list(global_config, project_config, providers);
    let target_id = if agent_id.trim().is_empty() {
        resolve_project_default_agent_id(project_config, &public_list)
    } else {
        agent_id.trim().to_string()
    };
    if target_id.is_empty() {
        return Err(PluginError::service_unavailable(
            "provider_unavailable",
            "该项目没有可用的 Agent。",
        ));
    }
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
    let execution = execution_config_from_global(global_config);
    if let Some(raw_agents) = global_config.get("agents").and_then(Value::as_array) {
        for raw_agent in raw_agents {
            if raw_agent.get("id").and_then(Value::as_str) != Some(target_id.as_str()) {
                continue;
            }
            if !inherit && !bound_ids.contains(&target_id) {
                break;
            }
            if let Some(resolved) =
                resolve_agent_full(raw_agent, project_config, &execution, providers)
            {
                return Ok(resolved);
            }
        }
    }
    Err(PluginError::service_unavailable(
        "provider_unavailable",
        format!("Agent {target_id} 不存在或未绑定到当前项目。"),
    ))
}

pub fn execution_timeout_limits(global_config: &Value) -> (i64, i64) {
    let execution = execution_config_from_global(global_config);
    (execution.default_timeout_seconds, execution.max_timeout_seconds)
}
