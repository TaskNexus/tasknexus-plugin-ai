use std::collections::BTreeMap;
use std::sync::Arc;

use axum::body::{Body, to_bytes};
use axum::extract::Path as AxumPath;
use axum::http::{HeaderMap, HeaderValue, Method, Request, StatusCode};
use axum::routing::post;
use axum::{Json, Router};
use serde_json::{Map, Value, json};
use sqlx::postgres::PgPoolOptions;
use tower::ServiceExt;

use crate::auth::{
    ACTION_AGENT_CHAT, ACTION_AGENT_RUN, CallerUser, PluginAccessPolicy, PluginActionRule,
    decode_header_value, evaluate_plugin_manage_permission, evaluate_project_action_permission,
    extract_header_username, parse_access_policy, require_pat_auth_header, verify_internal_token,
};
use crate::cleanup::cleanup_provider_specs;
use crate::config::{
    DEFAULT_MAX_TIMEOUT_SECONDS, execution_timeout_limits, find_dangerous_workspace_mode_reason,
    normalize_global_config, normalize_project_config, serialize_global_config,
    serialize_project_config, validate_env_key, validate_mcp_servers,
};
use crate::executor::{RunCollector, event_payload_without_type};
use crate::pipeline::extract_decision_signal;
use crate::providers::{
    extract_generic_auth_hints, invoke_provider_auth_login_command,
    invoke_provider_auth_logout_command, invoke_provider_auth_status_command,
    invoke_provider_build_command, invoke_provider_create_parse_state, invoke_provider_finalize,
    invoke_provider_list_models_command, invoke_provider_list_models_http_request,
    invoke_provider_parse_auth_output, invoke_provider_parse_auth_status,
    invoke_provider_parse_models_http_response, invoke_provider_parse_models_output,
    invoke_provider_parse_stdout_line, invoke_provider_resolve_presets,
    invoke_provider_version_command, normalize_provider_event, parse_built_command_envelope,
    parse_stdout_line_envelope, sanitize_auth_url, strip_ansi,
};
use crate::runner::{
    build_client_agent_http_probe_launcher, build_client_agent_launcher, check_vpn_healthy,
    decrypt_secret_batch, decrypt_secret_text, fetch_vpn_proxy_env, fetch_vpn_status,
    invoke_auth_session_rpc, parse_client_agent_target, parse_launcher_event_line,
    validate_transport_env, validate_transport_temp_files,
};
use crate::{
    AgentSession, AgentSessionStatus, AiPluginState, PLUGIN_ID, PLUGIN_VERSION,
    build_ai_runtime_module_catalog, build_ai_runtime_module_specs, build_service,
    merge_secret_env, normalize_auth_session_status,
};

const TEST_INTERNAL_TOKEN: &str = "test-internal-plugin-token";

fn build_test_state(host_url: String, internal_token: &str) -> Arc<AiPluginState> {
    let pool = PgPoolOptions::new()
        .connect_lazy("postgres://tasknexus:tasknexus@127.0.0.1:1/tasknexus")
        .unwrap();
    Arc::new(AiPluginState::new(
        pool,
        host_url,
        internal_token.to_string(),
        None,
    ))
}

async fn send_router_request(
    state: Arc<AiPluginState>,
    method: Method,
    uri: &str,
    headers: &[(&str, &str)],
    body: Option<Value>,
) -> (StatusCode, Value) {
    let mut builder = Request::builder().method(method).uri(uri);
    for (name, value) in headers {
        builder = builder.header(*name, *value);
    }
    let request = match body {
        Some(payload) => builder
            .header("content-type", "application/json")
            .body(Body::from(payload.to_string()))
            .unwrap(),
        None => builder.body(Body::empty()).unwrap(),
    };
    let response = build_service(state).oneshot(request).await.unwrap();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
    let json_body = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, json_body)
}

async fn spawn_mock_host(router: Router) -> String {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let _ = axum::serve(listener, router).await;
    });
    format!("http://{address}")
}

fn sample_provider_metadata() -> Value {
    json!({
        "key": "claude",
        "display_name": "Claude Code",
        "default_executable": "claude",
        "supported_auth_modes": ["api_key", "browser_oauth"],
        "credential_fields": [
            {
                "key": "ANTHROPIC_BASE_URL",
                "label": "API Base URL",
                "secret": false,
                "required": false
            },
            {
                "key": "ANTHROPIC_API_KEY",
                "label": "Anthropic API Key",
                "secret": true,
                "required": false
            }
        ],
        "secret_env_keys": ["ANTHROPIC_API_KEY"],
        "supported_presets": {
            "execution_mode": ["read_only", "workspace_edit", "auto"],
            "reasoning_effort": ["low", "medium", "high", "max"]
        },
        "option_fields": [
            {
                "key": "permission_mode",
                "type": "select",
                "values": ["default", "acceptEdits", "bypassPermissions"],
                "dangerous_values": ["bypassPermissions"],
                "scopes": ["default", "runtime"]
            },
            {
                "key": "skip_all_checks",
                "type": "bool",
                "dangerous": true,
                "scopes": ["default", "runtime"]
            },
            {
                "key": "max_turns",
                "type": "int",
                "min": 1,
                "max": 50,
                "scopes": ["default", "runtime"]
            }
        ]
    })
}

fn make_caller(id: i64, role: &str, is_superuser: bool) -> CallerUser {
    CallerUser {
        id,
        username: format!("user_{id}"),
        first_name: String::new(),
        platform_role: role.to_string(),
        is_superuser,
        avatar_file: String::new(),
    }
}

#[test]
fn test_delta_event_normalization_and_run_collector() {
    let normalized_legacy = normalize_provider_event(&json!({
        "type": "text_delta",
        "text": "hello "
    }));
    assert_eq!(normalized_legacy.len(), 1);
    assert_eq!(normalized_legacy[0]["type"], "delta");
    assert_eq!(normalized_legacy[0]["text"], "hello ");

    let normalized_delta = normalize_provider_event(&json!({
        "type": "delta",
        "text": "world"
    }));
    assert_eq!(normalized_delta.len(), 1);
    assert_eq!(normalized_delta[0]["type"], "delta");
    assert_eq!(normalized_delta[0]["text"], "world");

    let unknown = normalize_provider_event(&json!({
        "type": "unknown_kind",
        "text": "ignored"
    }));
    assert!(unknown.is_empty());

    let stripped = event_payload_without_type(&normalized_delta[0]);
    assert!(stripped.get("type").is_none());
    assert_eq!(stripped["text"], "world");

    let mut collector = RunCollector::default();
    collector.add(&json!({"type": "session", "native_session_id": "sess-native-01"}));
    collector.add(&normalized_legacy[0]);
    collector.add(&normalized_delta[0]);
    collector.add(&json!({"type": "thought", "text": "reasoning step"}));
    collector.add(&json!({
        "type": "tool_call",
        "id": "call-1",
        "name": "read_file",
        "input": {"path": "README.md"}
    }));
    collector.add(&json!({
        "type": "tool_result",
        "id": "call-1",
        "output": {"ok": true},
        "is_error": false
    }));
    collector.add(&json!({"type": "usage", "input_tokens": 120, "output_tokens": 45}));

    assert_eq!(collector.native_session_id, "sess-native-01");
    assert_eq!(collector.text(), "hello world");
    assert_eq!(collector.thoughts, vec!["reasoning step".to_string()]);
    assert_eq!(collector.tool_calls.len(), 1);
    assert_eq!(collector.tool_calls[0]["name"], "read_file");
    assert_eq!(collector.tool_calls[0]["output"]["ok"], true);
    assert_eq!(collector.usage["input_tokens"], 120);
    assert_eq!(collector.usage["output_tokens"], 45);

    let mut fallback_collector = RunCollector::default();
    fallback_collector.add(&json!({"type": "message", "text": "only final message"}));
    assert_eq!(fallback_collector.text(), "only final message");
}

#[test]
fn test_wasm_command_and_parse_envelope_schemas() {
    let runtime_contract_cmd = parse_built_command_envelope(&json!({
        "argv": ["claude", "-p", "--output-format", "stream-json"],
        "stdin": "solve the bug",
        "env": {"ANTHROPIC_MODEL": "claude-sonnet-4"},
        "temp_files": [
            {
                "name": "mcp.json",
                "content": "{\"mcpServers\":{}}",
                "mode": "0600",
                "scope": "runtime"
            }
        ]
    }))
    .unwrap();
    assert_eq!(
        runtime_contract_cmd.argv,
        vec!["claude", "-p", "--output-format", "stream-json"]
    );
    assert_eq!(runtime_contract_cmd.stdin.as_deref(), Some("solve the bug"));
    assert_eq!(
        runtime_contract_cmd.env.get("ANTHROPIC_MODEL").map(String::as_str),
        Some("claude-sonnet-4")
    );
    assert_eq!(runtime_contract_cmd.temp_files.len(), 1);

    let legacy_cmd = parse_built_command_envelope(&json!({
        "program": "codex",
        "args": ["exec", "--json"],
        "stdin_payload": "check status",
        "extra_env": {"OPENAI_MODEL": "o3"}
    }))
    .unwrap();
    assert_eq!(legacy_cmd.argv, vec!["codex", "exec", "--json"]);
    assert_eq!(legacy_cmd.stdin.as_deref(), Some("check status"));
    assert_eq!(
        legacy_cmd.env.get("OPENAI_MODEL").map(String::as_str),
        Some("o3")
    );

    assert!(parse_built_command_envelope(&json!({"argv": []})).is_err());

    let mut parse_state = json!({"count": 0});
    let parsed_events = parse_stdout_line_envelope(
        &json!({
            "events": [
                {"type": "text_delta", "text": "part1"},
                {"type": "usage", "input_tokens": 10}
            ],
            "state": {"count": 1}
        }),
        &mut parse_state,
    );
    assert_eq!(parse_state["count"], 1);
    assert_eq!(parsed_events.len(), 2);
    assert_eq!(parsed_events[0]["type"], "delta");
    assert_eq!(parsed_events[0]["text"], "part1");
    assert_eq!(parsed_events[1]["type"], "usage");

    let legacy_single = parse_stdout_line_envelope(
        &json!({"event": {"type": "thought", "text": "step"}}),
        &mut parse_state,
    );
    assert_eq!(legacy_single.len(), 1);
    assert_eq!(legacy_single[0]["type"], "thought");
}

#[tokio::test]
async fn test_wasm_provider_host_rpc_lifecycle() {
    let mock_router = Router::new().route(
        "/_internal/host/wasm/{plugin_id}/{method}",
        post(
            |headers: HeaderMap,
             AxumPath((plugin_id, method)): AxumPath<(String, String)>,
             Json(payload): Json<Value>| async move {
                let token = headers
                    .get("x-tasknexus-plugin-token")
                    .and_then(|value| value.to_str().ok())
                    .unwrap_or("");
                if token != TEST_INTERNAL_TOKEN {
                    return (
                        StatusCode::UNAUTHORIZED,
                        Json(json!({"detail": "invalid token"})),
                    );
                }
                assert_eq!(plugin_id, "ai_claude");
                let response = match method.as_str() {
                    "build_command" => json!({
                        "argv": ["claude", "-p", "--output-format", "stream-json"],
                        "stdin": payload["prompt"],
                        "env": {"CLAUDE_TRACE": "1"},
                        "temp_files": []
                    }),
                    "create_parse_state" => json!({"saw_delta": false}),
                    "parse_stdout_line" => json!({
                        "events": [
                            {"type": "text_delta", "text": payload["line"]}
                        ],
                        "state": {"saw_delta": true}
                    }),
                    "finalize" => json!({
                        "events": [
                            {"type": "usage", "output_tokens": 12}
                        ]
                    }),
                    "resolve_presets" => json!({
                        "permission_mode": "acceptEdits",
                        "effort": "high"
                    }),
                    "build_version_command" => json!({"argv": ["claude", "--version"]}),
                    "build_list_models_command" => json!({"argv": ["claude", "models"]}),
                    "parse_models_output" => json!({
                        "models": ["claude-sonnet-4"]
                    }),
                    "build_list_models_http_request" => json!({
                        "url": "https://api.anthropic.com/v1/models",
                        "headers": {"x-api-key": "sk-test"}
                    }),
                    "parse_models_http_response" => json!({
                        "models": ["claude-opus-4"]
                    }),
                    "build_auth_login_command" => json!({
                        "argv": ["claude", "login"],
                        "use_pty": true,
                        "flow": "browser_code",
                        "env": {"NO_BROWSER": "1"}
                    }),
                    "build_auth_status_command" => json!({"argv": ["claude", "auth", "status"]}),
                    "parse_auth_status" => json!({
                        "authenticated": true,
                        "account": "dev@example.com",
                        "detail": "ok"
                    }),
                    "parse_auth_output" => json!({
                        "auth_url": "https://claude.ai/oauth?code=1",
                        "user_code": "ABCD-1234",
                        "needs_input": true,
                        "input_prompt": "请输入授权码"
                    }),
                    "build_auth_logout_command" => json!({"argv": ["claude", "logout"]}),
                    _ => json!({}),
                };
                (StatusCode::OK, Json(response))
            },
        ),
    );
    let host_url = spawn_mock_host(mock_router).await;
    let client = reqwest::Client::new();
    let metadata = sample_provider_metadata();

    let built = invoke_provider_build_command(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        &json!({"prompt": "hi"}),
    )
    .await
    .unwrap();
    assert_eq!(built.argv[0], "claude");
    assert_eq!(built.stdin.as_deref(), Some("hi"));

    let mut parse_state = invoke_provider_create_parse_state(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
    )
    .await;
    assert_eq!(parse_state["saw_delta"], false);

    let line_events = invoke_provider_parse_stdout_line(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        "chunk-a",
        &mut parse_state,
    )
    .await;
    assert_eq!(parse_state["saw_delta"], true);
    assert_eq!(line_events.len(), 1);
    assert_eq!(line_events[0]["type"], "delta");
    assert_eq!(line_events[0]["text"], "chunk-a");

    let final_events = invoke_provider_finalize(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        0,
        "",
        &mut parse_state,
    )
    .await;
    assert_eq!(final_events.len(), 1);
    assert_eq!(final_events[0]["type"], "usage");

    let (presets, _) = invoke_provider_resolve_presets(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        &metadata,
        "workspace_edit",
        "high",
    )
    .await
    .unwrap();
    assert_eq!(presets["permission_mode"], "acceptEdits");

    let version_argv = invoke_provider_version_command(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        "claude",
    )
    .await;
    assert_eq!(version_argv, vec!["claude", "--version"]);

    let list_argv = invoke_provider_list_models_command(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        "claude",
    )
    .await
    .unwrap();
    assert_eq!(list_argv, vec!["claude", "models"]);

    let cli_models = invoke_provider_parse_models_output(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        "raw",
        "",
    )
    .await;
    assert_eq!(cli_models, vec!["claude-sonnet-4".to_string()]);

    let http_spec = invoke_provider_list_models_http_request(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        &BTreeMap::new(),
    )
    .await
    .unwrap()
    .unwrap();
    assert_eq!(http_spec["url"], "https://api.anthropic.com/v1/models");
    assert_eq!(http_spec["headers"]["x-api-key"], "sk-test");

    let http_models = invoke_provider_parse_models_http_response(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        "{}",
    )
    .await;
    assert_eq!(http_models, vec!["claude-opus-4".to_string()]);

    let login_spec = invoke_provider_auth_login_command(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        &metadata,
        "claude",
        &json!({}),
    )
    .await
    .unwrap();
    assert_eq!(login_spec.argv, vec!["claude", "login"]);
    assert!(login_spec.use_pty);
    assert_eq!(login_spec.flow, "browser_code");

    let status_argv = invoke_provider_auth_status_command(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        &metadata,
        "claude",
    )
    .await
    .unwrap();
    assert_eq!(status_argv, vec!["claude", "auth", "status"]);

    let status_parsed = invoke_provider_parse_auth_status(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        0,
        "logged in",
        "",
    )
    .await
    .unwrap();
    assert_eq!(status_parsed["authenticated"], true);
    assert_eq!(status_parsed["account"], "dev@example.com");

    let output_parsed = invoke_provider_parse_auth_output(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        "visit url",
    )
    .await
    .unwrap();
    assert_eq!(output_parsed["auth_url"], "https://claude.ai/oauth?code=1");
    assert_eq!(output_parsed["user_code"], "ABCD-1234");
    assert_eq!(output_parsed["needs_input"], true);

    let logout_argv = invoke_provider_auth_logout_command(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        "ai_claude",
        "claude",
        &metadata,
        "claude",
    )
    .await
    .unwrap();
    assert_eq!(logout_argv, vec!["claude", "logout"]);
}

#[test]
fn test_client_agent_launcher_secret_isolation_and_event_parsing() {
    let mut env = BTreeMap::new();
    env.insert("ANTHROPIC_API_KEY".to_string(), "sk-ant-super-secret".to_string());
    env.insert("HTTPS_PROXY".to_string(), "http://user:pass@127.0.0.1:7890".to_string());
    env.insert("PUBLIC_FLAG".to_string(), "enabled".to_string());

    let raw_temp_files = vec![json!({
        "rel_path": "mcp.json",
        "content": "{\"mcpServers\":{\"platform\":{\"url\":\"https://example.com/mcp\",\"headers\":{\"Authorization\":\"Bearer tnpat_secret_token_999\"}}}}",
        "mode": "0600",
        "scope": "runtime"
    })];
    let temp_files = validate_transport_temp_files(&raw_temp_files).unwrap();
    let (launcher_code, dispatch_env) = build_client_agent_launcher(
        "run-1",
        "session-1",
        "claude",
        "ai-sandbox",
        &["claude".to_string(), "-p".to_string()],
        Some("hello"),
        &env,
        &temp_files,
        120,
        "session_sandbox",
        "session",
    )
    .unwrap();

    assert!(!launcher_code.contains("sk-ant-super-secret"));
    assert!(!launcher_code.contains("user:pass@127.0.0.1"));
    assert!(!launcher_code.contains("tnpat_secret_token_999"));
    assert!(launcher_code.contains("TASKNEXUS_AI_SECRET_"));
    assert!(dispatch_env.values().any(|value| value == "sk-ant-super-secret"));
    assert!(
        dispatch_env
            .values()
            .any(|value| value == "http://user:pass@127.0.0.1:7890")
    );
    assert!(
        dispatch_env
            .values()
            .any(|value| value == "Bearer tnpat_secret_token_999")
    );

    let mut probe_headers = BTreeMap::new();
    probe_headers.insert("Authorization".to_string(), "Bearer sk-probe-123".to_string());
    let (probe_code, probe_env) = build_client_agent_http_probe_launcher(
        "https://api.example.com/v1/models",
        &probe_headers,
        &env,
        15,
    )
    .unwrap();
    assert!(!probe_code.contains("sk-probe-123"));
    assert!(
        probe_env
            .values()
            .any(|value| value == "Bearer sk-probe-123")
    );

    let (parsed, leftover) = parse_launcher_event_line(
        "2026-12-29T12:00:00Z __TN_AI_EVT__ {\"type\":\"stdout\",\"line\":\"ok\"}",
    );
    assert_eq!(leftover, "");
    assert_eq!(parsed.unwrap()["line"], "ok");

    let (bracketed_parsed, bracketed_leftover) = parse_launcher_event_line(
        "[2026-12-29T12:00:00.123Z] __TN_AI_EVT__ {\"type\":\"stdout\",\"line\":\"bracketed\"}",
    );
    assert_eq!(bracketed_leftover, "");
    assert_eq!(bracketed_parsed.unwrap()["line"], "bracketed");

    let (plain_event, plain_leftover) = parse_launcher_event_line("regular stderr text");
    assert!(plain_event.is_none());
    assert_eq!(plain_leftover, "regular stderr text");

    assert_eq!(
        parse_client_agent_target("client_agent:42:ai-sandbox").unwrap(),
        Some((42, "ai-sandbox".to_string()))
    );
    assert_eq!(
        parse_client_agent_target("client_agent:42:my-repo").unwrap(),
        Some((42, "my-repo".to_string()))
    );
    assert!(parse_client_agent_target("client_agent:42").is_err());
    assert!(parse_client_agent_target("client_agent:0:ai-sandbox").is_err());

    let mut forbidden_env = BTreeMap::new();
    forbidden_env.insert("LD_PRELOAD".to_string(), "/tmp/evil.so".to_string());
    assert!(validate_transport_env(&forbidden_env).is_err());

    let bad_temp_files = vec![json!({
        "rel_path": "../escape.json",
        "content": "{}",
        "mode": "0600",
        "scope": "runtime"
    })];
    assert!(validate_transport_temp_files(&bad_temp_files).is_err());
}

#[tokio::test]
async fn test_auth_pat_only_and_internal_token_fail_closed() {
    let mut empty_headers = HeaderMap::new();
    assert!(verify_internal_token(&empty_headers, "").is_err());
    assert!(verify_internal_token(&empty_headers, TEST_INTERNAL_TOKEN).is_err());

    empty_headers.insert(
        "x-tasknexus-plugin-token",
        HeaderValue::from_static("wrong-token"),
    );
    assert!(verify_internal_token(&empty_headers, TEST_INTERNAL_TOKEN).is_err());

    empty_headers.insert(
        "x-tasknexus-plugin-token",
        HeaderValue::from_static(TEST_INTERNAL_TOKEN),
    );
    assert!(verify_internal_token(&empty_headers, TEST_INTERNAL_TOKEN).is_ok());

    let mut jwt_headers = HeaderMap::new();
    jwt_headers.insert("x-tasknexus-auth-type", HeaderValue::from_static("jwt"));
    assert!(require_pat_auth_header(&jwt_headers).is_err());

    let mut pat_headers = HeaderMap::new();
    pat_headers.insert("x-tasknexus-auth-type", HeaderValue::from_static("pat"));
    assert!(require_pat_auth_header(&pat_headers).is_ok());

    assert_eq!(decode_header_value("%E5%BC%A0%E4%B8%89"), "张三");
    let mut encoded_user_headers = HeaderMap::new();
    encoded_user_headers.insert(
        "x-tasknexus-username",
        HeaderValue::from_static("%E6%9D%8E%E5%9B%9B"),
    );
    assert_eq!(extract_header_username(&encoded_user_headers), "李四");

    let state = build_test_state("http://127.0.0.1:1".to_string(), TEST_INTERNAL_TOKEN);

    let (health_status, health_body) =
        send_router_request(Arc::clone(&state), Method::GET, "/_internal/health", &[], None).await;
    assert_eq!(health_status, StatusCode::OK);
    assert_eq!(health_body["plugin_id"], PLUGIN_ID);
    assert_eq!(health_body["version"], env!("CARGO_PKG_VERSION"));
    assert_eq!(PLUGIN_VERSION, env!("CARGO_PKG_VERSION"));

    let internal_routes = [
        (Method::GET, "/_internal/manifest", None),
        (
            Method::POST,
            "/_internal/services/ai.runtime/call",
            Some(json!({"method": "get_run", "payload": {}})),
        ),
        (
            Method::POST,
            "/_internal/config/global/serialize",
            Some(json!({"config": {}})),
        ),
        (Method::GET, "/_internal/cleanup/providers", None),
        (
            Method::POST,
            "/_internal/hooks/task_deleted",
            Some(json!({"task_id": 1})),
        ),
        (
            Method::POST,
            "/_internal/periodic_tasks/reap_orphan_runs/run",
            Some(json!({})),
        ),
        (
            Method::POST,
            "/_internal/components/ai_agent_run/execute",
            Some(json!({"inputs": {}, "context": {}})),
        ),
    ];
    for (method, uri, body) in internal_routes {
        let (status, _) =
            send_router_request(Arc::clone(&state), method, uri, &[], body).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "route {uri} must fail closed");
    }

    let user_routes = [
        (Method::GET, "/api/chat/sessions", None),
        (Method::GET, "/api/ai/providers", None),
        (Method::GET, "/api/ai/machine-accounts", None),
        (
            Method::POST,
            "/api/ai/agents/check",
            Some(json!({"agent_id": "claude-main"})),
        ),
        (Method::GET, "/api/stream/ai/runs/1/events", None),
        (
            Method::GET,
            "/api/stream/ai/pipeline-sessions/runs/1/events",
            None,
        ),
    ];
    for (method, uri, body) in user_routes {
        let (status, _) = send_router_request(
            Arc::clone(&state),
            method,
            uri,
            &[("x-tasknexus-plugin-token", TEST_INTERNAL_TOKEN)],
            body,
        )
        .await;
        assert_eq!(status, StatusCode::UNAUTHORIZED, "route {uri} requires user id");
    }

    let pat_only_routes = [
        (Method::GET, "/api/public/ai/agents", None),
        (
            Method::POST,
            "/api/public/ai/runs",
            Some(json!({"project_id": 1, "prompt": "hi"})),
        ),
        (Method::GET, "/api/public/ai/sessions", None),
        (Method::GET, "/api/stream/public/ai/runs/1/events", None),
        (
            Method::POST,
            "/api/stream/public/ai/invoke",
            Some(json!({"project_id": 1, "prompt": "hi", "wait_seconds": 1})),
        ),
    ];
    for (method, uri, body) in pat_only_routes {
        let (status_jwt, body_jwt) = send_router_request(
            Arc::clone(&state),
            method.clone(),
            uri,
            &[
                ("x-tasknexus-plugin-token", TEST_INTERNAL_TOKEN),
                ("x-tasknexus-user-id", "7"),
                ("x-tasknexus-auth-type", "jwt"),
            ],
            body.clone(),
        )
        .await;
        assert_eq!(
            status_jwt,
            StatusCode::UNAUTHORIZED,
            "PAT-only route {uri} must reject JWT"
        );
        assert_eq!(body_jwt["code"], "unauthenticated");

        let (status_missing, _) = send_router_request(
            Arc::clone(&state),
            method,
            uri,
            &[
                ("x-tasknexus-plugin-token", TEST_INTERNAL_TOKEN),
                ("x-tasknexus-user-id", "7"),
            ],
            body,
        )
        .await;
        assert_eq!(
            status_missing,
            StatusCode::UNAUTHORIZED,
            "PAT-only route {uri} must reject missing auth type"
        );
    }
}

#[test]
fn test_rbac_owner_only_plugin_manage_and_developer_agent_run() {
    let owner = make_caller(1, "OWNER", false);
    let superuser = make_caller(2, "REPORTER", true);
    let maintainer = make_caller(3, "MAINTAINER", false);
    let developer = make_caller(4, "DEVELOPER", false);
    let reporter = make_caller(5, "REPORTER", false);

    assert!(owner.can_manage_plugins());
    assert!(superuser.can_manage_plugins());
    assert!(!maintainer.can_manage_plugins());
    assert!(!developer.can_manage_plugins());
    assert!(!reporter.can_manage_plugins());

    assert!(evaluate_plugin_manage_permission(&owner, None).is_ok());
    assert!(evaluate_plugin_manage_permission(&superuser, None).is_ok());
    assert_eq!(
        evaluate_plugin_manage_permission(&maintainer, None)
            .unwrap_err()
            .status,
        StatusCode::FORBIDDEN
    );

    let default_policy = PluginAccessPolicy::default();
    assert!(evaluate_project_action_permission(&developer, "DEVELOPER", ACTION_AGENT_RUN, &default_policy).is_ok());
    assert_eq!(
        evaluate_project_action_permission(&reporter, "REPORTER", ACTION_AGENT_RUN, &default_policy)
            .unwrap_err()
            .status,
        StatusCode::FORBIDDEN
    );
    assert!(evaluate_project_action_permission(&reporter, "REPORTER", ACTION_AGENT_CHAT, &default_policy).is_ok());

    let parsed_policy = parse_access_policy(
        &json!(["DEVELOPER", "MAINTAINER"]),
        &json!([99]),
        &json!({
            "agent.run": {
                "allowed_roles": ["DEVELOPER"],
                "allowed_user_ids": [5]
            }
        }),
    );
    assert!(
        evaluate_project_action_permission(&developer, "DEVELOPER", ACTION_AGENT_RUN, &parsed_policy)
            .is_ok()
    );
    assert_eq!(
        evaluate_project_action_permission(&reporter, "REPORTER", ACTION_AGENT_RUN, &parsed_policy)
            .unwrap_err()
            .status,
        StatusCode::FORBIDDEN
    );

    let mut custom_policy = PluginAccessPolicy::default();
    let mut run_rule = PluginActionRule::default();
    run_rule.allowed_user_ids.insert(5);
    custom_policy
        .action_permissions
        .insert(ACTION_AGENT_RUN.to_string(), run_rule);
    assert!(
        evaluate_project_action_permission(&reporter, "REPORTER", ACTION_AGENT_RUN, &custom_policy)
            .is_ok()
    );
}

#[tokio::test]
async fn test_decrypt_secret_fails_fast_and_merge_secret_env_preserves_masked() {
    let failing_router = Router::new().route(
        "/_internal/host/crypto/decrypt",
        post(|| async {
            (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"detail": "kms key unavailable"})),
            )
        }),
    );
    let failing_host = spawn_mock_host(failing_router).await;
    let client = reqwest::Client::new();

    let failed = decrypt_secret_text(&client, &failing_host, TEST_INTERNAL_TOKEN, "enc:v1:abc").await;
    assert!(failed.is_err());
    assert!(failed.unwrap_err().message.contains("解密"));

    let empty_plaintext_router = Router::new().route(
        "/_internal/host/crypto/decrypt",
        post(|| async { (StatusCode::OK, Json(json!({"plaintext": ""}))) }),
    );
    let empty_host = spawn_mock_host(empty_plaintext_router).await;
    let empty_failed = decrypt_secret_batch(
        &client,
        &empty_host,
        TEST_INTERNAL_TOKEN,
        &["enc:v1:secret".to_string()],
    )
    .await;
    assert!(empty_failed.is_err());
    assert!(empty_failed.unwrap_err().message.contains("结果为空"));

    let mut existing = BTreeMap::new();
    existing.insert("ANTHROPIC_API_KEY".to_string(), "sk-old-secret".to_string());
    let allowed = vec!["ANTHROPIC_API_KEY".to_string()];

    let kept_mask = merge_secret_env(
        Some(&json!({"ANTHROPIC_API_KEY": "***"})),
        &existing,
        Some(&allowed),
    )
    .unwrap();
    assert_eq!(
        kept_mask.get("ANTHROPIC_API_KEY").map(String::as_str),
        Some("sk-old-secret")
    );

    let kept_sentinel = merge_secret_env(
        Some(&json!({"ANTHROPIC_API_KEY": "__TN_SECRET_KEEP__"})),
        &existing,
        Some(&allowed),
    )
    .unwrap();
    assert_eq!(
        kept_sentinel.get("ANTHROPIC_API_KEY").map(String::as_str),
        Some("sk-old-secret")
    );

    let disallowed = merge_secret_env(
        Some(&json!({"OPENAI_API_KEY": "sk-other"})),
        &existing,
        Some(&allowed),
    );
    assert!(disallowed.is_err());
    assert!(validate_env_key("PATH", "secret_env").is_err());
    assert!(validate_env_key("DYLD_INSERT_LIBRARIES", "secret_env").is_err());
}

#[test]
fn test_dangerous_workspace_mode_gate() {
    let metadata = sample_provider_metadata();
    let empty_options = Map::new();

    assert_eq!(
        find_dangerous_workspace_mode_reason(Some(&metadata), "auto", &empty_options),
        "execution_mode=auto"
    );
    assert_eq!(
        find_dangerous_workspace_mode_reason(Some(&metadata), "read_only", &empty_options),
        ""
    );
    assert_eq!(
        find_dangerous_workspace_mode_reason(Some(&metadata), "workspace_edit", &empty_options),
        ""
    );

    let mut dangerous_bool = Map::new();
    dangerous_bool.insert("skip_all_checks".to_string(), Value::Bool(true));
    assert_eq!(
        find_dangerous_workspace_mode_reason(Some(&metadata), "workspace_edit", &dangerous_bool),
        "skip_all_checks=true"
    );

    let mut dangerous_select = Map::new();
    dangerous_select.insert(
        "permission_mode".to_string(),
        Value::String("bypassPermissions".to_string()),
    );
    assert_eq!(
        find_dangerous_workspace_mode_reason(Some(&metadata), "read_only", &dangerous_select),
        "permission_mode=bypassPermissions"
    );

    let mut builtin_dangerous = Map::new();
    builtin_dangerous.insert("full_auto".to_string(), Value::Bool(true));
    assert_eq!(
        find_dangerous_workspace_mode_reason(None, "read_only", &builtin_dangerous),
        "full_auto=true"
    );

    let mut safe_options = Map::new();
    safe_options.insert(
        "permission_mode".to_string(),
        Value::String("acceptEdits".to_string()),
    );
    safe_options.insert("skip_all_checks".to_string(), Value::Bool(false));
    assert_eq!(
        find_dangerous_workspace_mode_reason(Some(&metadata), "workspace_edit", &safe_options),
        ""
    );
}

#[tokio::test]
async fn test_vpn_egress_and_remote_auth_session_rpc() {
    let mock_router = Router::new()
        .route(
            "/_internal/host/services/vpn.egress/call",
            post(|Json(payload): Json<Value>| async move {
                let method = payload["method"].as_str().unwrap_or("");
                let client_agent_id = payload["payload"]["client_agent_id"].as_i64().unwrap_or(0);
                let result = match (method, client_agent_id) {
                    ("status", 9) => json!({
                        "available": true,
                        "healthy": true,
                        "proxy_url": "http://127.0.0.1:7890",
                        "no_proxy": "localhost,127.0.0.1"
                    }),
                    ("proxy_env", 9) => json!({
                        "environment": {
                            "HTTP_PROXY": "http://127.0.0.1:7890",
                            "HTTPS_PROXY": "http://127.0.0.1:7890",
                            "NO_PROXY": "localhost,127.0.0.1"
                        }
                    }),
                    ("status", 10) => json!({
                        "available": true,
                        "healthy": false,
                        "error": "VPN tunnel offline"
                    }),
                    _ => json!({"available": false}),
                };
                (StatusCode::OK, Json(result))
            }),
        )
        .route(
            "/_internal/host/client-agents/{agent_id}/auth-session/{action}",
            post(
                |AxumPath((agent_id, action)): AxumPath<(i32, String)>,
                 Json(payload): Json<Value>| async move {
                    let result = match action.as_str() {
                        "start" => json!({
                            "agent_id": agent_id,
                            "session_id": payload["session_id"],
                            "status": "running"
                        }),
                        "poll" => json!({
                            "found": true,
                            "status": "completed",
                            "return_code": 0,
                            "output_chunk": "\x1b[32mVisit https://auth.example.com/device?code=99\x1b[0m",
                            "next_seq": 42
                        }),
                        "cancel" => json!({
                            "status": "cancelled"
                        }),
                        _ => json!({"ok": true}),
                    };
                    (StatusCode::OK, Json(result))
                },
            ),
        );
    let host_url = spawn_mock_host(mock_router).await;
    let client = reqwest::Client::new();

    let healthy_status = fetch_vpn_status(&client, &host_url, TEST_INTERNAL_TOKEN, 9)
        .await
        .unwrap();
    assert_eq!(healthy_status["healthy"], true);
    assert!(check_vpn_healthy(&client, &host_url, TEST_INTERNAL_TOKEN, 9).await.is_ok());

    let proxy_env = fetch_vpn_proxy_env(&client, &host_url, TEST_INTERNAL_TOKEN, 9)
        .await
        .unwrap();
    assert_eq!(
        proxy_env.get("HTTPS_PROXY").map(String::as_str),
        Some("http://127.0.0.1:7890")
    );
    assert_eq!(
        proxy_env.get("NO_PROXY").map(String::as_str),
        Some("localhost,127.0.0.1")
    );

    let unhealthy = check_vpn_healthy(&client, &host_url, TEST_INTERNAL_TOKEN, 10).await;
    assert!(unhealthy.is_err());

    let poll_snapshot = invoke_auth_session_rpc(
        &client,
        &host_url,
        TEST_INTERNAL_TOKEN,
        9,
        "poll",
        &json!({"session_id": "auth-1"}),
    )
    .await
    .unwrap();
    assert_eq!(
        normalize_auth_session_status(
            poll_snapshot["status"].as_str().unwrap(),
            poll_snapshot["return_code"].as_i64().map(|code| code as i32)
        ),
        "succeeded"
    );
    assert_eq!(normalize_auth_session_status("completed", Some(1)), "failed");
    assert_eq!(normalize_auth_session_status("cancelled", None), "cancelled");
    assert_eq!(normalize_auth_session_status("timed_out", None), "timeout");

    let clean_output = strip_ansi(poll_snapshot["output_chunk"].as_str().unwrap());
    assert_eq!(clean_output, "Visit https://auth.example.com/device?code=99");
    let hints = extract_generic_auth_hints(
        "Open https://auth.example.com/device and enter code ABCD-1234. Paste authorization code:",
    );
    assert_eq!(hints["auth_url"], "https://auth.example.com/device");
    assert_eq!(hints["user_code"], "ABCD-1234");
    assert_eq!(hints["needs_input"], true);
    assert_eq!(sanitize_auth_url("javascript:alert(1)"), "");
    assert_eq!(
        sanitize_auth_url("https://claude.ai/login)."),
        "https://claude.ai/login"
    );
}

#[tokio::test]
async fn test_service_routing_runtime_pipeline_sessions_and_module_provider() {
    let state = build_test_state("http://127.0.0.1:1".to_string(), TEST_INTERNAL_TOKEN);
    let auth_headers = [("x-tasknexus-plugin-token", TEST_INTERNAL_TOKEN)];

    let runtime_methods = [
        ("start_run", StatusCode::UNAUTHORIZED),
        ("get_run", StatusCode::BAD_REQUEST),
        ("iter_events", StatusCode::BAD_REQUEST),
        ("wait", StatusCode::BAD_REQUEST),
        ("invoke", StatusCode::UNAUTHORIZED),
        ("get_run_snapshot", StatusCode::BAD_REQUEST),
        ("cancel_run", StatusCode::UNAUTHORIZED),
        ("cancel_run_by_id", StatusCode::BAD_REQUEST),
    ];
    for (method, expected_status) in runtime_methods {
        let (status, body) = send_router_request(
            Arc::clone(&state),
            Method::POST,
            "/_internal/services/ai.runtime/call",
            &auth_headers,
            Some(json!({"method": method, "payload": {}})),
        )
        .await;
        assert_eq!(
            status, expected_status,
            "ai.runtime.{method} returned unexpected status {status}: {body}"
        );
    }

    let (unknown_status, _) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/services/ai.runtime/call",
        &auth_headers,
        Some(json!({"method": "nonexistent_method", "payload": {}})),
    )
    .await;
    assert_eq!(unknown_status, StatusCode::NOT_FOUND);

    let (bad_session_status, _) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/services/ai.pipeline_sessions/call",
        &auth_headers,
        Some(json!({"method": "get_session_interaction", "payload": {}})),
    )
    .await;
    assert_eq!(bad_session_status, StatusCode::BAD_REQUEST);

    let (respond_unauth_status, _) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/services/ai.pipeline_sessions/call",
        &auth_headers,
        Some(json!({"method": "respond_interaction", "payload": {"action": "approve"}})),
    )
    .await;
    assert_eq!(respond_unauth_status, StatusCode::UNAUTHORIZED);

    let (cleanup_status, cleanup_body) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/services/ai.run_cleanup.pipeline_platform_token/call",
        &auth_headers,
        Some(json!({"method": "cleanup", "payload": {}})),
    )
    .await;
    assert_eq!(cleanup_status, StatusCode::OK);
    assert_eq!(cleanup_body["ok"], true);
    assert_eq!(cleanup_body["deleted"], 0);

    let (bad_module_status, _) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/services/agent.module_provider.ai_runtime/call",
        &auth_headers,
        Some(json!({"method": "set_module_version", "payload": {"module_id": "other", "version": "1.0.0"}})),
    )
    .await;
    assert_eq!(bad_module_status, StatusCode::BAD_REQUEST);

    let (bad_version_status, _) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/services/agent.module_provider.ai_runtime/call",
        &auth_headers,
        Some(json!({"method": "set_module_version", "payload": {"module_id": "runtime.node", "version": "../bad"}})),
    )
    .await;
    assert_eq!(bad_version_status, StatusCode::BAD_REQUEST);

    let global_with_node = json!({
        "execution": {
            "node_version": "24.11.0"
        }
    });
    let catalog = build_ai_runtime_module_catalog(&global_with_node);
    assert_eq!(catalog.as_array().unwrap().len(), 1);
    assert_eq!(catalog[0]["id"], "runtime.node");
    assert_eq!(catalog[0]["configured_version"], "24.11.0");

    let linux_specs = build_ai_runtime_module_specs(
        &global_with_node,
        &json!({"agent": {"features": ["ai"], "os": "linux"}}),
    );
    assert_eq!(linux_specs.as_array().unwrap().len(), 1);
    assert_eq!(linux_specs[0]["bins"]["node"], "bin/node");

    let windows_specs = build_ai_runtime_module_specs(
        &global_with_node,
        &json!({"agent": {"features": ["ai"], "os": "windows"}}),
    );
    assert_eq!(windows_specs[0]["bins"]["node"], "node.exe");

    let non_ai_specs = build_ai_runtime_module_specs(
        &global_with_node,
        &json!({"agent": {"features": ["build"], "os": "linux"}}),
    );
    assert!(non_ai_specs.as_array().unwrap().is_empty());

    let empty_node_specs = build_ai_runtime_module_specs(
        &json!({"execution": {"node_version": ""}}),
        &json!({"agent": {"features": ["ai"], "os": "linux"}}),
    );
    assert!(empty_node_specs.as_array().unwrap().is_empty());

    let (parsed_raw, needs_decision, summary) = extract_decision_signal(
        "{\"needs_human_decision\": true, \"decision_summary\": \"请确认是否执行生产发布\"}",
    );
    assert!(parsed_raw);
    assert!(needs_decision);
    assert_eq!(summary, "请确认是否执行生产发布");

    let (parsed_fence, needs_fence, summary_fence) = extract_decision_signal(
        "已完成分析：\n```json\n{\"needs_human_decision\": false, \"summary\": \"无需确认\"}\n```",
    );
    assert!(parsed_fence);
    assert!(!needs_fence);
    assert_eq!(summary_fence, "无需确认");

    let (parsed_plain, _, _) = extract_decision_signal("纯文本回复，没有 JSON。");
    assert!(!parsed_plain);
}

#[tokio::test]
async fn test_config_handlers_and_cleanup_providers() {
    let mut providers = BTreeMap::new();
    providers.insert("claude".to_string(), sample_provider_metadata());

    let normalized_global = normalize_global_config(
        &json!({
            "agents": [
                {
                    "id": "claude-main",
                    "name": "Claude 主力",
                    "provider": "claude",
                    "default_model": "claude-sonnet-4",
                    "timeout_seconds": 600,
                    "working_dir": "/legacy/path",
                    "secret_env": {"ANTHROPIC_API_KEY": "legacy"}
                }
            ],
            "execution": {
                "node_version": "24.11.0",
                "default_timeout_seconds": 900,
                "max_timeout_seconds": 3600,
                "max_concurrency": 6,
                "max_runs_per_user": 3,
                "max_automation_concurrency": 10
            }
        }),
        &providers,
    )
    .unwrap();
    assert_eq!(normalized_global["execution"]["max_timeout_seconds"], 3600);
    assert!(normalized_global["agents"][0].get("working_dir").is_none());
    assert!(normalized_global["agents"][0].get("secret_env").is_none());
    assert_eq!(execution_timeout_limits(&normalized_global), (900, 3600));

    let bad_timeout = normalize_global_config(
        &json!({
            "agents": [],
            "execution": {
                "default_timeout_seconds": 5000,
                "max_timeout_seconds": 3600
            }
        }),
        &providers,
    );
    assert!(bad_timeout.is_err());

    let blocked_mcp = validate_mcp_servers(Some(&json!([
        {"name": "meta", "url": "http://169.254.169.254/latest/meta-data"}
    ])));
    assert!(blocked_mcp.is_err());

    let serialized_global = serialize_global_config(&json!({
        "agents": [
            {
                "id": "claude-main",
                "provider": "claude",
                "working_dir": "/legacy",
                "home_dir": "/legacy-home",
                "runner": "local"
            }
        ]
    }));
    assert_eq!(
        serialized_global["execution"]["max_timeout_seconds"],
        DEFAULT_MAX_TIMEOUT_SECONDS
    );
    assert!(serialized_global["agents"][0].get("working_dir").is_none());
    assert!(serialized_global["agents"][0].get("runner").is_none());

    let normalized_project = normalize_project_config(
        &json!({
            "inherit_global_agents": false,
            "bound_agent_ids": ["claude-main"],
            "default_agent_id": "claude-main",
            "execution_agent_ids": [12],
            "allow_workspace_dangerous_mode": true,
            "agent_overrides": {
                "claude-main": {
                    "timeout_seconds": 1800,
                    "default_model": "claude-sonnet-4"
                }
            }
        }),
        &normalized_global,
        &providers,
    )
    .unwrap();
    assert_eq!(normalized_project["allow_workspace_dangerous_mode"], true);
    assert_eq!(
        normalized_project["agent_overrides"]["claude-main"]["timeout_seconds"],
        1800
    );

    let overflow_project = normalize_project_config(
        &json!({
            "inherit_global_agents": true,
            "agent_overrides": {
                "claude-main": {
                    "timeout_seconds": 7200
                }
            }
        }),
        &normalized_global,
        &providers,
    );
    assert!(overflow_project.is_err());

    let unknown_key_project = normalize_project_config(
        &json!({"unexpected_key": 1}),
        &normalized_global,
        &providers,
    );
    assert!(unknown_key_project.is_err());

    let serialized_project = serialize_project_config(&normalized_project, &normalized_global);
    assert_eq!(serialized_project["max_timeout_seconds"], 3600);

    let state = build_test_state("http://127.0.0.1:1".to_string(), TEST_INTERNAL_TOKEN);
    let auth_headers = [("x-tasknexus-plugin-token", TEST_INTERNAL_TOKEN)];

    let (global_ser_status, global_ser_body) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/config/global/serialize",
        &auth_headers,
        Some(json!({"config": {"agents": []}})),
    )
    .await;
    assert_eq!(global_ser_status, StatusCode::OK);
    assert_eq!(
        global_ser_body["config"]["execution"]["max_timeout_seconds"],
        DEFAULT_MAX_TIMEOUT_SECONDS
    );

    let (providers_status, providers_body) = send_router_request(
        Arc::clone(&state),
        Method::GET,
        "/_internal/cleanup/providers",
        &auth_headers,
        None,
    )
    .await;
    assert_eq!(providers_status, StatusCode::OK);
    let specs = providers_body["providers"].as_array().unwrap();
    assert_eq!(specs.len(), 2);
    assert_eq!(specs[0]["key"], "agent_runs");
    assert_eq!(specs[0]["default_enabled"], true);
    assert_eq!(specs[1]["key"], "chat_sessions");
    assert_eq!(specs[1]["default_enabled"], false);
    assert_eq!(cleanup_provider_specs().as_array().unwrap().len(), 2);

    let (bad_preview_status, _) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/cleanup/preview",
        &auth_headers,
        Some(json!({"provider_key": "unknown_provider", "retention_days": 30})),
    )
    .await;
    assert_eq!(bad_preview_status, StatusCode::BAD_REQUEST);

    let (bad_run_status, _) = send_router_request(
        Arc::clone(&state),
        Method::POST,
        "/_internal/cleanup/run",
        &auth_headers,
        Some(json!({"provider_key": "unknown_provider", "retention_days": 30})),
    )
    .await;
    assert_eq!(bad_run_status, StatusCode::BAD_REQUEST);
}

#[test]
fn test_plugin_manifest_completeness() {
    let manifest: Value = serde_json::from_str(include_str!("../plugin.json")).unwrap();
    assert_eq!(manifest["id"], "ai");
    assert_eq!(manifest["version"], env!("CARGO_PKG_VERSION"));
    assert_eq!(manifest["runtime"], "http_worker");

    assert_eq!(manifest["permissions"]["agent.chat"], "REPORTER");
    assert_eq!(manifest["permissions"]["agent.run"], "DEVELOPER");
    assert_eq!(manifest["permission_groups"].as_array().unwrap().len(), 1);

    let services: Vec<&str> = manifest["services"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    for required_service in [
        "ai.agents",
        "ai.runtime",
        "ai.pipeline_sessions",
        "ai.run_cleanup.pipeline_platform_token",
        "agent.module_provider.ai_runtime",
    ] {
        assert!(
            services.contains(&required_service),
            "missing service {required_service}"
        );
    }

    let pat_only_routes: Vec<&str> = manifest["pat_only_routes"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(pat_only_routes.contains(&"/api/public/ai"));
    assert!(pat_only_routes.contains(&"/api/stream/public/ai"));

    let periodic_tasks: Vec<&str> = manifest["periodic_tasks"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|item| item["name"].as_str())
        .collect();
    assert!(periodic_tasks.contains(&"reap_orphan_runs"));
    assert!(periodic_tasks.contains(&"cleanup_old_events"));

    let cleanup_providers: Vec<&str> = manifest["cleanup_providers"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|item| item["key"].as_str())
        .collect();
    assert!(cleanup_providers.contains(&"agent_runs"));
    assert!(cleanup_providers.contains(&"chat_sessions"));

    let component = &manifest["components"][0];
    assert_eq!(component["code"], "ai_agent_run");

    let input_props = component["inputs_schema"]["properties"]
        .as_object()
        .unwrap();
    let expected_inputs = [
        "agent_id",
        "prompt",
        "model",
        "execution_mode",
        "reasoning_effort",
        "options",
        "mcp_servers",
        "external_session_key",
        "enable_platform_mcp",
        "platform_mcp_tools",
        "run_in_workspace",
        "autotest_device_id",
        "interactive_mode",
        "human_wait_timeout_seconds",
        "timeout_action",
        "timeout_seconds",
        "fail_on_error",
    ];
    assert_eq!(input_props.len(), 17);
    for input_key in expected_inputs {
        assert!(input_props.contains_key(input_key), "missing input {input_key}");
    }

    let output_props = component["outputs_schema"]["properties"]
        .as_object()
        .unwrap();
    let expected_outputs = [
        "run_id",
        "session_id",
        "chat_url",
        "interaction_state",
        "decision_comment",
        "decision_source",
        "turn_count",
        "native_session_id",
        "status",
        "content",
        "usage",
        "error",
    ];
    assert_eq!(output_props.len(), 12);
    for output_key in expected_outputs {
        assert!(
            output_props.contains_key(output_key),
            "missing output {output_key}"
        );
    }
}

#[test]
fn test_agent_session_state_machine() {
    let mut session = AgentSession::start(
        "session-1".to_string(),
        "claude".to_string(),
        "claude-sonnet-4".to_string(),
        "检查仓库变更".to_string(),
        3,
    )
    .unwrap();
    assert_eq!(session.status, AgentSessionStatus::Running);
    let seq = session
        .record_tool_checkpoint(
            "git_status".to_string(),
            json!({}),
            json!({"clean": true}),
            true,
            1000,
        )
        .unwrap();
    assert_eq!(seq, 1);

    session
        .request_human_clarification("是否继续部署？".to_string())
        .unwrap();
    assert_eq!(session.status, AgentSessionStatus::WaitingHuman);

    session
        .submit_human_clarification("确认继续".to_string())
        .unwrap();
    assert_eq!(session.status, AgentSessionStatus::Running);

    session.complete("部署已完成".to_string()).unwrap();
    assert_eq!(session.status, AgentSessionStatus::Completed);
    assert_eq!(session.final_output.as_deref(), Some("部署已完成"));
}
