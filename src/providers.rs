use std::collections::{BTreeMap, HashSet};
use std::time::Duration;

use futures::future::join_all;
use serde_json::{Map, Value, json};
use sqlx::{PgPool, Row};
use url::Url;

use crate::error::PluginError;

pub const KNOWN_WASM_PROVIDERS: [(&str, &str); 8] = [
    ("ai_antigravity", "antigravity"),
    ("ai_claude", "claude"),
    ("ai_codebuddy", "codebuddy"),
    ("ai_codex", "codex"),
    ("ai_cursor", "cursor"),
    ("ai_deepseek", "deepseek"),
    ("ai_gemini", "gemini"),
    ("ai_kiro", "kiro"),
];

pub const ALLOWED_AUTH_MODES: [&str; 3] = ["browser_oauth", "api_key", "adc"];
pub const ALLOWED_AUTH_FLOWS: [&str; 3] = ["browser_code", "browser_poll", "device_code"];
pub const ALLOWED_EXECUTION_MODES: [&str; 3] = ["read_only", "workspace_edit", "auto"];
pub const ALLOWED_REASONING_EFFORTS: [&str; 4] = ["low", "medium", "high", "max"];
pub const RUNTIME_EVENT_TYPES: [&str; 8] = [
    "session",
    "delta",
    "thought",
    "tool_call",
    "tool_result",
    "message",
    "usage",
    "error",
];

const PROVIDER_SERVICE_PREFIX: &str = "ai.provider.";
const INPUT_PROMPT_KEYWORDS: [&str; 7] = [
    "authorization code",
    "paste code",
    "enter code",
    "verification code",
    "paste the code",
    "callback url",
    "redirect url",
];

#[derive(Debug, Clone, PartialEq)]
pub struct BuiltProviderCommand {
    pub argv: Vec<String>,
    pub stdin: Option<String>,
    pub env: BTreeMap<String, String>,
    pub temp_files: Vec<Value>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct AuthLoginCommandSpec {
    pub argv: Vec<String>,
    pub use_pty: bool,
    pub flow: String,
    pub env: BTreeMap<String, String>,
}

pub fn default_provider_icon(provider_key: &str) -> &'static str {
    match provider_key {
        "antigravity" => "icon-[ri--planet-line]",
        "claude" => "icon-[ri--claude-line]",
        "codex" => "icon-[ri--openai-line]",
        "cursor" => "icon-[ri--cursor-ai-line]",
        "deepseek" => "icon-[ri--deepseek-line]",
        "gemini" => "icon-[ri--gemini-line]",
        "kiro" => "icon-[ri--ghost-line]",
        _ => "",
    }
}

fn default_provider_display_name(provider_key: &str) -> &'static str {
    match provider_key {
        "antigravity" => "Antigravity",
        "claude" => "Claude Code",
        "codebuddy" => "CodeBuddy",
        "codex" => "Codex",
        "cursor" => "Cursor",
        "deepseek" => "DeepSeek",
        "gemini" => "Gemini",
        "kiro" => "Kiro",
        _ => "",
    }
}

fn default_provider_executable(provider_key: &str) -> &'static str {
    match provider_key {
        "antigravity" => "agy",
        "claude" => "claude",
        "codebuddy" => "codebuddy",
        "codex" => "codex",
        "cursor" => "cursor-agent",
        "deepseek" => "dsh",
        "gemini" => "gemini",
        "kiro" => "kiro-cli",
        _ => "",
    }
}

pub fn default_plugin_id_for_provider(provider_key: &str) -> String {
    for (plugin_id, key) in KNOWN_WASM_PROVIDERS {
        if key == provider_key {
            return plugin_id.to_string();
        }
    }
    format!("ai_{provider_key}")
}

fn attach_internal_token(
    request: reqwest::RequestBuilder,
    internal_token: &str,
) -> reqwest::RequestBuilder {
    let trimmed = internal_token.trim();
    if trimmed.is_empty() {
        request
    } else {
        request.header("x-tasknexus-plugin-token", trimmed)
    }
}

fn default_option_dangerous_values(option_key: &str, values: &[String]) -> Vec<Value> {
    let mut dangerous = Vec::new();
    for candidate in values {
        if matches!(
            (option_key, candidate.as_str()),
            ("permission_mode", "danger-full-access")
                | ("permission_mode", "bypassPermissions")
                | ("approval_mode", "yolo")
                | ("sandbox", "danger-full-access")
        ) {
            dangerous.push(Value::String(candidate.clone()));
        }
    }
    dangerous
}

fn normalize_credential_fields(
    raw_fields: Option<&Value>,
    legacy_secret_keys: &[String],
) -> Vec<Value> {
    let mut normalized = Vec::new();
    let mut seen = HashSet::new();
    if let Some(items) = raw_fields.and_then(Value::as_array) {
        if !items.is_empty() {
            for item in items {
                let Some(object) = item.as_object() else {
                    continue;
                };
                let key = object
                    .get("key")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if key.is_empty() || !seen.insert(key.clone()) {
                    continue;
                }
                let raw_type = object
                    .get("type")
                    .and_then(Value::as_str)
                    .unwrap_or("secret")
                    .trim();
                let field_type = match raw_type {
                    "secret" | "url" | "text" | "select" => raw_type,
                    _ => "text",
                };
                let label = object
                    .get("label")
                    .and_then(Value::as_str)
                    .filter(|value| !value.is_empty())
                    .unwrap_or(&key)
                    .to_string();
                let placeholder = object
                    .get("placeholder")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let description = object
                    .get("description")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let mut entry = Map::new();
                entry.insert("key".to_string(), Value::String(key));
                entry.insert("label".to_string(), Value::String(label));
                entry.insert("type".to_string(), Value::String(field_type.to_string()));
                entry.insert("placeholder".to_string(), Value::String(placeholder));
                entry.insert("description".to_string(), Value::String(description));
                if field_type == "select" {
                    let choices = normalize_choices(object.get("choices"), object.get("options"));
                    let default_value = object
                        .get("default")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    entry.insert("choices".to_string(), Value::Array(choices));
                    entry.insert("default".to_string(), Value::String(default_value));
                }
                normalized.push(Value::Object(entry));
            }
            return normalized;
        }
    }
    for key in legacy_secret_keys {
        let cleaned = key.trim();
        if cleaned.is_empty() || !seen.insert(cleaned.to_string()) {
            continue;
        }
        normalized.push(json!({
            "key": cleaned,
            "label": cleaned,
            "type": "secret",
            "placeholder": "",
            "description": ""
        }));
    }
    normalized
}

fn normalize_choices(raw_choices: Option<&Value>, raw_options: Option<&Value>) -> Vec<Value> {
    if let Some(items) = raw_choices.and_then(Value::as_array) {
        let mut choices = Vec::new();
        for item in items {
            if let Some(object) = item.as_object() {
                let value = object
                    .get("value")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let label = object
                    .get("label")
                    .and_then(Value::as_str)
                    .filter(|text| !text.is_empty())
                    .unwrap_or(&value)
                    .to_string();
                choices.push(json!({ "value": value, "label": label }));
            }
        }
        if !choices.is_empty() {
            return choices;
        }
    }
    let mut choices = Vec::new();
    if let Some(items) = raw_options.and_then(Value::as_array) {
        for item in items {
            let value = item.as_str().unwrap_or("").to_string();
            choices.push(json!({ "value": value, "label": value }));
        }
    }
    choices
}

fn normalize_option_fields(raw_fields: Option<&Value>) -> Vec<Value> {
    let mut normalized = Vec::new();
    let Some(items) = raw_fields.and_then(Value::as_array) else {
        return normalized;
    };
    for item in items {
        let Some(object) = item.as_object() else {
            continue;
        };
        let key = object
            .get("key")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        if key.is_empty() {
            continue;
        }
        let field_type = object
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("string")
            .trim()
            .to_string();
        let label = object
            .get("label")
            .and_then(Value::as_str)
            .filter(|text| !text.is_empty())
            .unwrap_or(&key)
            .to_string();
        let scope = match object.get("scope").and_then(Value::as_str).unwrap_or("runtime") {
            "agent" => "agent",
            _ => "runtime",
        };
        let description = object
            .get("description")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let mut entry = Map::new();
        entry.insert("key".to_string(), Value::String(key.clone()));
        entry.insert("label".to_string(), Value::String(label));
        entry.insert("type".to_string(), Value::String(field_type.clone()));
        entry.insert("scope".to_string(), Value::String(scope.to_string()));
        if field_type == "select" {
            let choices = normalize_choices(object.get("choices"), object.get("options"));
            let choice_values: Vec<String> = choices
                .iter()
                .filter_map(|choice| choice.get("value").and_then(Value::as_str).map(str::to_string))
                .collect();
            let default_value = object.get("default").cloned().unwrap_or_else(|| {
                choice_values
                    .first()
                    .cloned()
                    .map(Value::String)
                    .unwrap_or_else(|| Value::String(String::new()))
            });
            let dangerous_values = object
                .get("dangerous_values")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_else(|| default_option_dangerous_values(&key, &choice_values));
            entry.insert("choices".to_string(), Value::Array(choices));
            entry.insert("default".to_string(), default_value);
            entry.insert("dangerous_values".to_string(), Value::Array(dangerous_values));
        } else if field_type == "bool" {
            let default_value = object.get("default").cloned().unwrap_or(Value::Bool(false));
            entry.insert("default".to_string(), default_value);
            if let Some(dangerous) = object.get("dangerous").and_then(Value::as_bool) {
                entry.insert("dangerous".to_string(), Value::Bool(dangerous));
            } else if matches!(
                key.as_str(),
                "full_auto" | "skip_permissions" | "force" | "trust_all_tools"
            ) {
                entry.insert("dangerous".to_string(), Value::Bool(true));
            }
        } else {
            let default_value = object
                .get("default")
                .cloned()
                .unwrap_or_else(|| Value::String(String::new()));
            entry.insert("default".to_string(), default_value);
        }
        entry.insert("description".to_string(), Value::String(description));
        normalized.push(Value::Object(entry));
    }
    normalized
}

fn normalize_supported_presets(raw_presets: Option<&Value>) -> Value {
    let mut result = Map::new();
    let Some(object) = raw_presets.and_then(Value::as_object) else {
        return Value::Object(result);
    };
    for (preset_key, allowed) in [
        ("execution_mode", ALLOWED_EXECUTION_MODES.as_slice()),
        ("reasoning_effort", ALLOWED_REASONING_EFFORTS.as_slice()),
    ] {
        let Some(raw_values) = object.get(preset_key).and_then(Value::as_array) else {
            continue;
        };
        let mut values = Vec::new();
        let mut seen = HashSet::new();
        for item in raw_values {
            let Some(text) = item.as_str().map(str::trim) else {
                continue;
            };
            if allowed.contains(&text) && seen.insert(text.to_string()) {
                values.push(Value::String(text.to_string()));
            }
        }
        if !values.is_empty() {
            result.insert(preset_key.to_string(), Value::Array(values));
        }
    }
    Value::Object(result)
}

fn normalize_auth(raw_auth: Option<&Value>, credential_fields: &[Value]) -> Value {
    let auth_object = raw_auth.and_then(Value::as_object);
    let mut modes = Vec::new();
    if let Some(raw_modes) = auth_object
        .and_then(|object| object.get("modes"))
        .and_then(Value::as_array)
    {
        for mode in raw_modes {
            let cleaned = mode.as_str().unwrap_or("").trim();
            if ALLOWED_AUTH_MODES.contains(&cleaned)
                && !modes.iter().any(|existing| existing == cleaned)
            {
                modes.push(cleaned.to_string());
            }
        }
    }
    let login_argv = auth_object
        .and_then(|object| object.get("login_argv"))
        .and_then(Value::as_array)
        .cloned();
    let status_argv = auth_object
        .and_then(|object| object.get("status_argv"))
        .and_then(Value::as_array)
        .cloned();
    let logout_argv = auth_object
        .and_then(|object| object.get("logout_argv"))
        .and_then(Value::as_array)
        .cloned();
    let login_argv_present = login_argv.as_ref().is_some_and(|items| !items.is_empty());
    let status_argv_present = status_argv.as_ref().is_some_and(|items| !items.is_empty());
    let logout_argv_present = logout_argv.as_ref().is_some_and(|items| !items.is_empty());
    if modes.is_empty() {
        if login_argv_present {
            modes.push("browser_oauth".to_string());
        }
        if !credential_fields.is_empty() || modes.is_empty() {
            modes.push("api_key".to_string());
        }
    }
    let raw_default = auth_object
        .and_then(|object| object.get("default_mode"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let default_mode = if modes.iter().any(|item| item == raw_default) {
        raw_default.to_string()
    } else {
        modes[0].clone()
    };

    let raw_browser = auth_object
        .and_then(|object| object.get("browser_login"))
        .and_then(Value::as_object);
    let supported = raw_browser
        .and_then(|object| object.get("supported"))
        .and_then(Value::as_bool)
        .unwrap_or(login_argv_present);
    let raw_flow = raw_browser
        .and_then(|object| object.get("flow"))
        .and_then(Value::as_str)
        .or_else(|| {
            auth_object
                .and_then(|object| object.get("login_flow"))
                .and_then(Value::as_str)
        })
        .unwrap_or("browser_code")
        .trim();
    let flow = if ALLOWED_AUTH_FLOWS.contains(&raw_flow) {
        raw_flow
    } else {
        "browser_code"
    };
    let label = raw_browser
        .and_then(|object| object.get("label"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let description = raw_browser
        .and_then(|object| object.get("description"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let input_placeholder = raw_browser
        .and_then(|object| object.get("input_placeholder"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let supports_status = raw_browser
        .and_then(|object| object.get("supports_status"))
        .and_then(Value::as_bool)
        .unwrap_or(status_argv_present);
    let supports_logout = raw_browser
        .and_then(|object| object.get("supports_logout"))
        .and_then(Value::as_bool)
        .unwrap_or(logout_argv_present);
    let options = raw_browser
        .and_then(|object| object.get("options"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let mut result = json!({
        "modes": modes,
        "default_mode": default_mode,
        "browser_login": {
            "supported": supported,
            "flow": flow,
            "label": label,
            "description": description,
            "input_placeholder": input_placeholder,
            "supports_status": supports_status,
            "supports_logout": supports_logout,
            "options": options
        }
    });
    if let Some(map) = result.as_object_mut() {
        if let Some(items) = login_argv {
            map.insert("login_argv".to_string(), Value::Array(items));
        }
        if let Some(items) = status_argv {
            map.insert("status_argv".to_string(), Value::Array(items));
        }
        if let Some(items) = logout_argv {
            map.insert("logout_argv".to_string(), Value::Array(items));
        }
    }
    result
}

pub fn normalize_provider_metadata(raw: &Value, key: &str) -> Value {
    let object = raw.as_object();
    let provider_key = object
        .and_then(|map| map.get("provider"))
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(key)
        .trim()
        .to_string();
    let fallback_display = default_provider_display_name(&provider_key);
    let display_name = object
        .and_then(|map| map.get("display_name"))
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(if fallback_display.is_empty() {
            &provider_key
        } else {
            fallback_display
        })
        .to_string();
    let icon = object
        .and_then(|map| map.get("icon"))
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or_else(|| default_provider_icon(&provider_key))
        .to_string();
    let fallback_executable = default_provider_executable(&provider_key);
    let default_executable = object
        .and_then(|map| map.get("default_executable"))
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(if fallback_executable.is_empty() {
            &provider_key
        } else {
            fallback_executable
        })
        .to_string();
    let default_runner = object
        .and_then(|map| map.get("default_runner"))
        .and_then(Value::as_str)
        .unwrap_or("direct")
        .to_string();
    let supports_native_session = object
        .and_then(|map| map.get("supports_native_session"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let supports_model_override = object
        .and_then(|map| map.get("supports_model_override"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let supports_dynamic_mcp = object
        .and_then(|map| map.get("supports_dynamic_mcp"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let supports_dynamic_models = object
        .and_then(|map| map.get("supports_dynamic_models"))
        .and_then(Value::as_bool)
        .unwrap_or(supports_model_override && provider_key != "kiro");
    let suggested_models: Vec<Value> = object
        .and_then(|map| map.get("suggested_models"))
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(|text| Value::String(text.to_string())))
                .collect()
        })
        .unwrap_or_default();
    let legacy_secret_keys: Vec<String> = object
        .and_then(|map| map.get("secret_env_keys"))
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    let credential_fields = normalize_credential_fields(
        object.and_then(|map| map.get("credential_fields")),
        &legacy_secret_keys,
    );
    let secret_env_keys: Vec<Value> = credential_fields
        .iter()
        .filter(|field| field.get("type").and_then(Value::as_str) == Some("secret"))
        .filter_map(|field| {
            field
                .get("key")
                .and_then(Value::as_str)
                .map(|key_name| Value::String(key_name.to_string()))
        })
        .collect();
    let auth = normalize_auth(object.and_then(|map| map.get("auth")), &credential_fields);
    let option_fields = normalize_option_fields(object.and_then(|map| map.get("option_fields")));
    let supported_presets =
        normalize_supported_presets(object.and_then(|map| map.get("supported_presets")));

    json!({
        "provider": provider_key,
        "display_name": display_name,
        "icon": icon,
        "default_executable": default_executable,
        "default_runner": default_runner,
        "supports_native_session": supports_native_session,
        "supports_model_override": supports_model_override,
        "supports_dynamic_mcp": supports_dynamic_mcp,
        "supported_presets": supported_presets,
        "suggested_models": suggested_models,
        "credential_fields": credential_fields,
        "secret_env_keys": secret_env_keys,
        "auth": auth,
        "option_fields": option_fields,
        "supports_dynamic_models": supports_dynamic_models,
        "enabled": true
    })
}

pub fn split_runtime_option_fields(metadata: &Value) -> Vec<Value> {
    metadata
        .get("option_fields")
        .and_then(Value::as_array)
        .map(|fields| {
            fields
                .iter()
                .filter(|field| {
                    field
                        .get("key")
                        .and_then(Value::as_str)
                        .is_some_and(|key| !key.is_empty())
                        && field.get("scope").and_then(Value::as_str) != Some("agent")
                })
                .cloned()
                .collect()
        })
        .unwrap_or_default()
}

pub async fn resolve_provider_plugin_id(pool: &PgPool, provider_key: &str) -> String {
    let target_service = format!("{PROVIDER_SERVICE_PREFIX}{provider_key}");
    if let Ok(rows) = sqlx::query(
        "SELECT plugin_id, manifest
         FROM public.plugin_system_installedplugin
         WHERE enabled = true
         ORDER BY plugin_id ASC",
    )
    .fetch_all(pool)
    .await
    {
        for row in rows {
            let plugin_id: String = row.try_get("plugin_id").unwrap_or_default();
            let manifest: Value = row.try_get("manifest").unwrap_or_else(|_| json!({}));
            if let Some(services) = manifest.get("services").and_then(Value::as_array) {
                for service in services {
                    let name = service
                        .as_str()
                        .or_else(|| service.get("name").and_then(Value::as_str));
                    if name == Some(target_service.as_str()) {
                        return plugin_id;
                    }
                }
            }
            if plugin_id == format!("ai_{provider_key}") {
                return plugin_id;
            }
        }
    }
    default_plugin_id_for_provider(provider_key)
}

pub async fn discover_providers(
    pool: &PgPool,
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
) -> BTreeMap<String, Value> {
    let mut enabled_from_database: BTreeMap<String, (String, String)> = BTreeMap::new();
    let mut disabled_plugins: HashSet<String> = HashSet::new();

    if let Ok(rows) = sqlx::query(
        "SELECT plugin_id, enabled, name, manifest
         FROM public.plugin_system_installedplugin
         ORDER BY plugin_id ASC",
    )
    .fetch_all(pool)
    .await
    {
        for row in rows {
            let plugin_id: String = row.try_get("plugin_id").unwrap_or_default();
            let enabled: bool = row.try_get("enabled").unwrap_or(false);
            let display_name: String = row.try_get("name").unwrap_or_default();
            let manifest: Value = row.try_get("manifest").unwrap_or_else(|_| json!({}));
            if !enabled {
                disabled_plugins.insert(plugin_id);
                continue;
            }
            let mut matched_key = None;
            if let Some(services) = manifest.get("services").and_then(Value::as_array) {
                for service in services {
                    let service_name = service
                        .as_str()
                        .or_else(|| service.get("name").and_then(Value::as_str));
                    if let Some(name) = service_name {
                        if let Some(provider_key) = name.strip_prefix(PROVIDER_SERVICE_PREFIX) {
                            if !provider_key.trim().is_empty() {
                                matched_key = Some(provider_key.trim().to_string());
                                break;
                            }
                        }
                    }
                }
            }
            if matched_key.is_none() {
                if let Some(provider_key) = plugin_id.strip_prefix("ai_") {
                    if !provider_key.trim().is_empty() {
                        matched_key = Some(provider_key.trim().to_string());
                    }
                }
            }
            if let Some(provider_key) = matched_key {
                enabled_from_database.insert(provider_key, (plugin_id, display_name));
            }
        }
    }

    let mut candidates: BTreeMap<String, (String, Option<String>)> = BTreeMap::new();
    for (provider_key, (plugin_id, display_name)) in &enabled_from_database {
        candidates.insert(
            provider_key.clone(),
            (plugin_id.clone(), Some(display_name.clone())),
        );
    }
    for (plugin_id, provider_key) in KNOWN_WASM_PROVIDERS {
        if !disabled_plugins.contains(plugin_id) && !candidates.contains_key(provider_key) {
            candidates.insert(provider_key.to_string(), (plugin_id.to_string(), None));
        }
    }

    let trimmed_host = host_url.trim().trim_end_matches('/');
    let probe_futures: Vec<_> = candidates
        .iter()
        .map(|(provider_key, (plugin_id, _))| {
            let client = http_client.clone();
            let host = trimmed_host.to_string();
            let token = internal_token.to_string();
            let key = provider_key.clone();
            let current_plugin_id = plugin_id.clone();
            async move {
                if host.is_empty() {
                    return (key, None, false);
                }
                let wasm_url =
                    format!("{host}/_internal/host/wasm/{current_plugin_id}/get_metadata");
                match attach_internal_token(client.post(&wasm_url), &token)
                    .timeout(Duration::from_secs(3))
                    .json(&json!({}))
                    .send()
                    .await
                {
                    Ok(response) if response.status().is_success() => {
                        let parsed = response.json::<Value>().await.ok().map(unwrap_wasm_envelope);
                        return (key, parsed, true);
                    }
                    Ok(_) => {
                        let service_url = format!(
                            "{host}/_internal/host/services/{PROVIDER_SERVICE_PREFIX}{key}/call"
                        );
                        if let Ok(service_response) =
                            attach_internal_token(client.post(&service_url), &token)
                                .timeout(Duration::from_secs(3))
                                .json(&json!({ "method": "get_metadata", "payload": {} }))
                                .send()
                                .await
                        {
                            if service_response.status().is_success() {
                                let parsed = service_response
                                    .json::<Value>()
                                    .await
                                    .ok()
                                    .map(unwrap_wasm_envelope);
                                return (key, parsed, true);
                            }
                        }
                        return (key, None, true);
                    }
                    Err(_) => return (key, None, false),
                }
            }
        })
        .collect();

    let probe_results = join_all(probe_futures).await;
    let mut providers = BTreeMap::new();
    for (provider_key, maybe_raw, host_reachable) in probe_results {
        if let Some(raw_metadata) = maybe_raw {
            providers.insert(
                provider_key.clone(),
                normalize_provider_metadata(&raw_metadata, &provider_key),
            );
        } else if !host_reachable {
            if let Some((_, display_name)) = enabled_from_database.get(&provider_key) {
                let fallback = json!({
                    "provider": provider_key,
                    "display_name": display_name,
                    "default_executable": default_provider_executable(&provider_key),
                    "supports_native_session": true,
                    "supports_model_override": true,
                    "supports_dynamic_mcp": provider_key != "kiro",
                });
                providers.insert(
                    provider_key.clone(),
                    normalize_provider_metadata(&fallback, &provider_key),
                );
            }
        }
    }
    providers
}

fn unwrap_wasm_envelope(value: Value) -> Value {
    if let Some(object) = value.as_object() {
        if object.get("ok").and_then(Value::as_bool) == Some(true) {
            if let Some(data) = object.get("data") {
                return data.clone();
            }
        }
    }
    value
}

pub async fn invoke_provider_wasm(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    method: &str,
    payload: &Value,
) -> Result<Value, PluginError> {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Err(PluginError::service_unavailable(
            "provider_unavailable",
            "未配置宿主内部服务地址，无法调用厂商插件。",
        ));
    }
    let wasm_url = format!("{trimmed_host}/_internal/host/wasm/{plugin_id}/{method}");
    let wasm_response = attach_internal_token(http_client.post(&wasm_url), internal_token)
        .timeout(Duration::from_secs(15))
        .json(payload)
        .send()
        .await
        .map_err(|error| {
            PluginError::service_unavailable(
                "provider_unavailable",
                format!("调用厂商插件 {plugin_id}.{method} 失败：{error}"),
            )
        })?;

    if wasm_response.status().is_success() {
        let parsed: Value = wasm_response.json().await.map_err(|error| {
            PluginError::internal(format!("解析厂商插件 {plugin_id}.{method} 响应失败：{error}"))
        })?;
        return extract_wasm_result(plugin_id, method, parsed);
    }

    if wasm_response.status().as_u16() == 404 {
        let service_url =
            format!("{trimmed_host}/_internal/host/services/{PROVIDER_SERVICE_PREFIX}{provider_key}/call");
        let service_response = attach_internal_token(http_client.post(&service_url), internal_token)
            .timeout(Duration::from_secs(15))
            .json(&json!({ "method": method, "payload": payload }))
            .send()
            .await
            .map_err(|error| {
                PluginError::service_unavailable(
                    "provider_unavailable",
                    format!("调用厂商服务 {provider_key}.{method} 失败：{error}"),
                )
            })?;
        if service_response.status().is_success() {
            let parsed: Value = service_response.json().await.map_err(|error| {
                PluginError::internal(format!(
                    "解析厂商服务 {provider_key}.{method} 响应失败：{error}"
                ))
            })?;
            return extract_wasm_result(plugin_id, method, parsed);
        }
        let status_code = service_response.status().as_u16();
        let body_text = service_response.text().await.unwrap_or_default();
        return Err(PluginError::service_unavailable(
            "provider_unavailable",
            format!("厂商插件 {plugin_id}.{method} 返回异常（HTTP {status_code}）：{body_text}"),
        ));
    }

    let status_code = wasm_response.status().as_u16();
    let body_text = wasm_response.text().await.unwrap_or_default();
    let detail = serde_json::from_str::<Value>(&body_text)
        .ok()
        .and_then(|value| {
            value
                .get("error")
                .or_else(|| value.get("detail"))
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .unwrap_or(body_text);
    if status_code == 400 {
        return Err(PluginError::bad_request(detail));
    }
    Err(PluginError::service_unavailable(
        "provider_unavailable",
        format!("厂商插件 {plugin_id}.{method} 调用失败（HTTP {status_code}）：{detail}"),
    ))
}

fn extract_wasm_result(plugin_id: &str, method: &str, value: Value) -> Result<Value, PluginError> {
    if let Some(object) = value.as_object() {
        if object.get("ok").and_then(Value::as_bool) == Some(false) {
            let message = object
                .get("error")
                .and_then(Value::as_str)
                .unwrap_or("厂商插件执行失败。");
            return Err(PluginError::bad_request(format!(
                "厂商插件 {plugin_id}.{method} 返回错误：{message}"
            )));
        }
        if object.get("ok").and_then(Value::as_bool) == Some(true) {
            if let Some(data) = object.get("data") {
                return Ok(data.clone());
            }
        }
    }
    Ok(value)
}

pub fn parse_built_command_envelope(raw: &Value) -> Result<BuiltProviderCommand, PluginError> {
    let object = raw
        .as_object()
        .ok_or_else(|| PluginError::bad_request("厂商插件 build_command 返回值必须是对象。"))?;

    if let Some(raw_argv) = object.get("argv").and_then(Value::as_array) {
        let argv: Vec<String> = raw_argv
            .iter()
            .filter_map(|item| match item {
                Value::String(text) => Some(text.clone()),
                Value::Number(number) => Some(number.to_string()),
                _ => None,
            })
            .collect();
        if argv.is_empty() {
            return Err(PluginError::bad_request("厂商插件没有返回命令 argv。"));
        }
        let stdin = match object.get("stdin") {
            None | Some(Value::Null) => None,
            Some(Value::String(text)) => Some(text.clone()),
            Some(other) => Some(other.to_string()),
        };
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
        let temp_files = object
            .get("temp_files")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        return Ok(BuiltProviderCommand {
            argv,
            stdin,
            env,
            temp_files,
        });
    }

    if let Some(program) = object
        .get("program")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        let mut argv = vec![program.to_string()];
        if let Some(args) = object.get("args").and_then(Value::as_array) {
            for arg in args {
                if let Some(text) = arg.as_str() {
                    argv.push(text.to_string());
                }
            }
        }
        let stdin = object
            .get("stdin_payload")
            .and_then(Value::as_str)
            .map(str::to_string);
        let mut env = BTreeMap::new();
        if let Some(extra_env) = object.get("extra_env").and_then(Value::as_object) {
            for (key, value) in extra_env {
                if let Some(text) = value.as_str() {
                    env.insert(key.clone(), text.to_string());
                }
            }
        }
        return Ok(BuiltProviderCommand {
            argv,
            stdin,
            env,
            temp_files: Vec::new(),
        });
    }

    Err(PluginError::bad_request("厂商插件没有返回有效的命令结构。"))
}

pub fn normalize_provider_event(raw: &Value) -> Vec<Value> {
    let Some(object) = raw.as_object() else {
        return Vec::new();
    };
    if let Some(raw_type) = object.get("type").and_then(Value::as_str) {
        let normalized_type = if raw_type == "text_delta" {
            "delta"
        } else {
            raw_type
        };
        if RUNTIME_EVENT_TYPES.contains(&normalized_type) {
            let mut normalized = object.clone();
            normalized.insert("type".to_string(), Value::String(normalized_type.to_string()));
            return vec![Value::Object(normalized)];
        }
    }
    if let Some(event_type) = object.get("event_type").and_then(Value::as_str) {
        let mut events = Vec::new();
        if let Some(session_id) = object
            .get("session_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
        {
            events.push(json!({
                "type": "session",
                "native_session_id": session_id
            }));
        }
        if let Some(text) = object
            .get("text")
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
        {
            if event_type == "result" {
                events.push(json!({ "type": "message", "text": text }));
            } else if event_type == "error" {
                events.push(json!({ "type": "error", "message": text }));
            } else {
                events.push(json!({ "type": "delta", "text": text }));
            }
        }
        return events;
    }
    Vec::new()
}

pub fn parse_stdout_line_envelope(raw: &Value, state: &mut Value) -> Vec<Value> {
    if let Some(items) = raw.as_array() {
        return items.iter().flat_map(normalize_provider_event).collect();
    }
    let Some(object) = raw.as_object() else {
        return Vec::new();
    };
    if let Some(next_state) = object.get("state") {
        if next_state.is_object() {
            *state = next_state.clone();
        }
    }
    if let Some(items) = object.get("events").and_then(Value::as_array) {
        return items.iter().flat_map(normalize_provider_event).collect();
    }
    if let Some(single_event) = object.get("event") {
        if !single_event.is_null() {
            return normalize_provider_event(single_event);
        }
    }
    if object.get("type").is_some() {
        return normalize_provider_event(raw);
    }
    Vec::new()
}

pub async fn invoke_provider_build_command(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    request: &Value,
) -> Result<BuiltProviderCommand, PluginError> {
    let raw = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "build_command",
        request,
    )
    .await?;
    parse_built_command_envelope(&raw)
}

pub async fn invoke_provider_create_parse_state(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
) -> Value {
    match invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "create_parse_state",
        &json!({}),
    )
    .await
    {
        Ok(value) if value.is_object() => value,
        _ => json!({}),
    }
}

pub async fn invoke_provider_parse_stdout_line(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    line: &str,
    state: &mut Value,
) -> Vec<Value> {
    match invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "parse_stdout_line",
        &json!({ "line": line, "state": state }),
    )
    .await
    {
        Ok(raw) => parse_stdout_line_envelope(&raw, state),
        Err(error) => vec![json!({
            "type": "error",
            "message": format!("解析输出失败：{}", error.message)
        })],
    }
}

pub async fn invoke_provider_finalize(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    return_code: i32,
    stderr_text: &str,
    state: &mut Value,
) -> Vec<Value> {
    match invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "finalize",
        &json!({
            "return_code": return_code,
            "stderr_text": stderr_text,
            "state": state
        }),
    )
    .await
    {
        Ok(raw) => parse_stdout_line_envelope(&raw, state),
        Err(_) => {
            if return_code != 0 && state.get("error_emitted").and_then(Value::as_bool) != Some(true)
            {
                let trimmed = stderr_text.trim();
                let message = if trimmed.is_empty() {
                    format!("厂商 CLI 进程异常退出（退出码 {return_code}）。")
                } else {
                    let chars: Vec<char> = trimmed.chars().collect();
                    if chars.len() > 2000 {
                        chars[chars.len() - 2000..].iter().collect()
                    } else {
                        trimmed.to_string()
                    }
                };
                vec![json!({ "type": "error", "message": message })]
            } else {
                Vec::new()
            }
        }
    }
}

pub async fn invoke_provider_resolve_presets(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    metadata: &Value,
    execution_mode: &str,
    reasoning_effort: &str,
) -> Result<(Map<String, Value>, Vec<String>), PluginError> {
    let mut requested: Vec<(&str, String)> = Vec::new();
    for (preset_key, raw_value, allowed) in [
        ("execution_mode", execution_mode, ALLOWED_EXECUTION_MODES.as_slice()),
        ("reasoning_effort", reasoning_effort, ALLOWED_REASONING_EFFORTS.as_slice()),
    ] {
        let value = raw_value.trim();
        if value.is_empty() || value == "default" {
            continue;
        }
        if !allowed.contains(&value) {
            return Err(PluginError::bad_request(format!(
                "{preset_key} 必须是 default、{} 之一。",
                allowed.join("、")
            )));
        }
        requested.push((preset_key, value.to_string()));
    }
    if requested.is_empty() {
        return Ok((Map::new(), Vec::new()));
    }
    let supported = metadata.get("supported_presets").and_then(Value::as_object);
    let mut applicable = Map::new();
    let mut ignored = Vec::new();
    for (preset_key, value) in &requested {
        let is_supported = supported
            .and_then(|map| map.get(*preset_key))
            .and_then(Value::as_array)
            .is_some_and(|values| values.iter().any(|item| item.as_str() == Some(value.as_str())));
        if is_supported {
            applicable.insert((*preset_key).to_string(), Value::String(value.clone()));
        } else {
            ignored.push((*preset_key).to_string());
        }
    }
    if applicable.is_empty() {
        return Ok((Map::new(), ignored));
    }

    let runtime_keys: HashSet<String> = split_runtime_option_fields(metadata)
        .iter()
        .filter_map(|field| field.get("key").and_then(Value::as_str).map(str::to_string))
        .collect();

    let raw_resolved = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "resolve_presets",
        &Value::Object(applicable.clone()),
    )
    .await;

    let resolved_map = match raw_resolved {
        Ok(value) => value
            .get("options")
            .and_then(Value::as_object)
            .or_else(|| value.as_object())
            .cloned()
            .unwrap_or_default(),
        Err(_) => {
            return Ok((Map::new(), requested.into_iter().map(|(key, _)| key.to_string()).collect()));
        }
    };

    let mut filtered = Map::new();
    for (option_key, option_value) in resolved_map {
        if runtime_keys.contains(&option_key) {
            filtered.insert(option_key, option_value);
        }
    }
    Ok((filtered, ignored))
}

fn extract_string_argv(raw: &Value) -> Vec<String> {
    let array = raw
        .as_array()
        .or_else(|| raw.get("argv").and_then(Value::as_array));
    array
        .map(|items| {
            items
                .iter()
                .filter_map(|item| match item {
                    Value::String(text) if !text.is_empty() => Some(text.clone()),
                    _ => None,
                })
                .collect()
        })
        .unwrap_or_default()
}

pub async fn invoke_provider_version_command(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    executable: &str,
) -> Vec<String> {
    if let Ok(raw) = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "build_version_command",
        &json!({ "executable": executable }),
    )
    .await
    {
        let argv = extract_string_argv(&raw);
        if !argv.is_empty() {
            return argv;
        }
    }
    vec![executable.to_string(), "--version".to_string()]
}

pub async fn invoke_provider_list_models_command(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    executable: &str,
) -> Option<Vec<String>> {
    let raw = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "build_list_models_command",
        &json!({ "executable": executable }),
    )
    .await
    .ok()?;
    let argv = extract_string_argv(&raw);
    if argv.is_empty() { None } else { Some(argv) }
}

pub async fn invoke_provider_parse_models_output(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    stdout: &str,
    stderr: &str,
) -> Vec<String> {
    let Ok(raw) = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "parse_models_output",
        &json!({ "stdout": stdout, "stderr": stderr }),
    )
    .await
    else {
        return Vec::new();
    };
    extract_model_list(&raw)
}

pub async fn invoke_provider_list_models_http_request(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    env: &BTreeMap<String, String>,
) -> Result<Option<Value>, PluginError> {
    let raw = match invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "build_list_models_http_request",
        &json!({ "env": env }),
    )
    .await
    {
        Ok(value) => value,
        Err(error) if error.status.as_u16() == 400 => return Err(error),
        Err(_) => return Ok(None),
    };
    if raw.is_null() {
        return Ok(None);
    }
    if raw.get("url").and_then(Value::as_str).is_some_and(|url| !url.trim().is_empty()) {
        return Ok(Some(raw));
    }
    Ok(None)
}

pub async fn invoke_provider_parse_models_http_response(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    body: &str,
) -> Vec<String> {
    let Ok(raw) = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "parse_models_http_response",
        &json!({ "body": body }),
    )
    .await
    else {
        return Vec::new();
    };
    extract_model_list(&raw)
}

fn extract_model_list(raw: &Value) -> Vec<String> {
    let array = raw
        .as_array()
        .or_else(|| raw.get("models").and_then(Value::as_array));
    array
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(|item| item.trim().to_string())
                .filter(|item| !item.is_empty())
                .collect()
        })
        .unwrap_or_default()
}

pub async fn invoke_provider_auth_login_command(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    metadata: &Value,
    executable: &str,
    login_options: &Value,
) -> Result<AuthLoginCommandSpec, PluginError> {
    let default_flow = metadata
        .pointer("/auth/browser_login/flow")
        .and_then(Value::as_str)
        .unwrap_or("browser_code")
        .to_string();

    if let Ok(raw) = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "build_auth_login_command",
        &json!({
            "executable": executable,
            "login_options": login_options
        }),
    )
    .await
    {
        let argv = extract_string_argv(&raw);
        if !argv.is_empty() {
            let use_pty = raw
                .get("use_pty")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let flow = raw
                .get("flow")
                .and_then(Value::as_str)
                .filter(|value| !value.trim().is_empty())
                .unwrap_or(&default_flow)
                .to_string();
            let mut env = BTreeMap::new();
            if let Some(raw_env) = raw.get("env").and_then(Value::as_object) {
                for (key, value) in raw_env {
                    if let Some(text) = value.as_str() {
                        env.insert(key.clone(), text.to_string());
                    }
                }
            }
            return Ok(AuthLoginCommandSpec {
                argv,
                use_pty,
                flow,
                env,
            });
        }
    }

    if let Some(login_argv) = metadata.pointer("/auth/login_argv").and_then(Value::as_array) {
        let mut argv: Vec<String> = login_argv
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect();
        if !argv.is_empty() {
            if !executable.trim().is_empty() {
                argv[0] = executable.trim().to_string();
            }
            return Ok(AuthLoginCommandSpec {
                argv,
                use_pty: true,
                flow: default_flow,
                env: BTreeMap::new(),
            });
        }
    }

    let display_name = metadata
        .get("display_name")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .unwrap_or(provider_key);
    Err(PluginError::bad_request(format!(
        "厂商 {display_name} 暂不支持远程终端登录。"
    )))
}

pub async fn invoke_provider_auth_status_command(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    metadata: &Value,
    executable: &str,
) -> Option<Vec<String>> {
    if let Ok(raw) = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "build_auth_status_command",
        &json!({ "executable": executable }),
    )
    .await
    {
        let argv = extract_string_argv(&raw);
        if !argv.is_empty() {
            return Some(argv);
        }
    }
    if let Some(status_argv) = metadata.pointer("/auth/status_argv").and_then(Value::as_array) {
        let mut argv: Vec<String> = status_argv
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect();
        if !argv.is_empty() {
            if !executable.trim().is_empty() {
                argv[0] = executable.trim().to_string();
            }
            return Some(argv);
        }
    }
    None
}

pub async fn invoke_provider_parse_auth_status(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    return_code: i32,
    stdout: &str,
    stderr: &str,
) -> Option<Value> {
    invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "parse_auth_status",
        &json!({
            "return_code": return_code,
            "stdout": stdout,
            "stderr": stderr
        }),
    )
    .await
    .ok()
    .filter(Value::is_object)
}

pub async fn invoke_provider_parse_auth_output(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    output: &str,
) -> Option<Value> {
    invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "parse_auth_output",
        &json!({ "output": output }),
    )
    .await
    .ok()
    .filter(Value::is_object)
}

pub async fn invoke_provider_auth_logout_command(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    plugin_id: &str,
    provider_key: &str,
    metadata: &Value,
    executable: &str,
) -> Option<Vec<String>> {
    if let Ok(raw) = invoke_provider_wasm(
        http_client,
        host_url,
        internal_token,
        plugin_id,
        provider_key,
        "build_auth_logout_command",
        &json!({ "executable": executable }),
    )
    .await
    {
        let argv = extract_string_argv(&raw);
        if !argv.is_empty() {
            return Some(argv);
        }
    }
    if let Some(logout_argv) = metadata.pointer("/auth/logout_argv").and_then(Value::as_array) {
        let mut argv: Vec<String> = logout_argv
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect();
        if !argv.is_empty() {
            if !executable.trim().is_empty() {
                argv[0] = executable.trim().to_string();
            }
            return Some(argv);
        }
    }
    None
}

pub fn strip_ansi(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut cleaned = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == 0x1b && index + 1 < bytes.len() {
            let next = bytes[index + 1];
            if next == b'[' {
                index += 2;
                while index < bytes.len() && !(0x40..=0x7e).contains(&bytes[index]) {
                    index += 1;
                }
                if index < bytes.len() {
                    index += 1;
                }
                continue;
            }
            if next == b']' {
                index += 2;
                while index < bytes.len() {
                    if bytes[index] == 0x07 {
                        index += 1;
                        break;
                    }
                    if bytes[index] == 0x1b && index + 1 < bytes.len() && bytes[index + 1] == b'\\'
                    {
                        index += 2;
                        break;
                    }
                    index += 1;
                }
                continue;
            }
            if (0x40..=0x5f).contains(&next) {
                index += 2;
                continue;
            }
        }
        cleaned.push(bytes[index]);
        index += 1;
    }
    String::from_utf8_lossy(&cleaned)
        .replace("\r\n", "\n")
        .replace('\r', "\n")
}

pub fn sanitize_auth_url(raw_url: &str) -> String {
    let trimmed = raw_url
        .trim()
        .trim_end_matches(|character| matches!(character, '.' | ',' | ';' | ':' | '!' | '?' | ')' | ']' | '}' | '\'' | '"'));
    if trimmed.is_empty() {
        return String::new();
    }
    if trimmed
        .chars()
        .any(|character| matches!(character, '\r' | '\n' | '\0' | ' ' | '\t'))
    {
        return String::new();
    }
    let Ok(parsed) = Url::parse(trimmed) else {
        return String::new();
    };
    if parsed.scheme() != "https" || parsed.host_str().is_none_or(str::is_empty) {
        return String::new();
    }
    trimmed.to_string()
}

pub fn extract_generic_auth_hints(output: &str) -> Value {
    let cleaned = strip_ansi(output);
    let mut auth_url = String::new();
    let mut search_slice = cleaned.as_str();
    while let Some(position) = search_slice.find("https://") {
        let candidate_slice = &search_slice[position..];
        let end = candidate_slice
            .find(|character: char| {
                character.is_whitespace()
                    || matches!(character, '<' | '>' | '"' | '\'' | '`')
                    || (character as u32) < 0x20
            })
            .unwrap_or(candidate_slice.len());
        let candidate = sanitize_auth_url(&candidate_slice[..end]);
        if !candidate.is_empty() {
            auth_url = candidate;
            break;
        }
        search_slice = &candidate_slice[end.max(8)..];
    }

    let user_code = find_device_code(&cleaned);
    let lowered = cleaned.to_ascii_lowercase();
    let needs_input = INPUT_PROMPT_KEYWORDS
        .iter()
        .any(|keyword| lowered.contains(keyword));
    json!({
        "auth_url": auth_url,
        "user_code": user_code,
        "needs_input": needs_input,
        "input_prompt": "",
        "hint": ""
    })
}

fn find_device_code(text: &str) -> String {
    for token in text.split(|character: char| {
        !(character.is_ascii_alphanumeric() || character == '-')
    }) {
        if let Some((left, right)) = token.split_once('-') {
            if !right.contains('-')
                && (4..=5).contains(&left.len())
                && (4..=5).contains(&right.len())
                && left
                    .bytes()
                    .all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit())
                && right
                    .bytes()
                    .all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit())
            {
                return token.to_string();
            }
        }
    }
    String::new()
}
