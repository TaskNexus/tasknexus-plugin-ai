use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;
use std::time::{Duration, Instant};

use serde_json::{Map, Value, json};
use sqlx::{PgPool, Row};
use tokio::io::{AsyncReadExt, AsyncSeekExt};

use crate::config::{FORBIDDEN_ENV_KEYS, FORBIDDEN_ENV_PREFIXES, is_valid_env_key_syntax};
use crate::error::PluginError;

pub const CLIENT_AGENT_TARGET_PREFIX: &str = "client_agent:";
pub const AI_SANDBOX_WORKSPACE: &str = "ai-sandbox";
pub const EVENT_FRAME_PREFIX: &str = "__TN_AI_EVT__ ";

const LOWERCASE_PROXY_ENV_KEYS: [&str; 4] = ["http_proxy", "https_proxy", "all_proxy", "no_proxy"];
const PROXY_ENV_KEYS: [&str; 6] = [
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
];
const PROXY_ENV_ALL_KEYS: [&str; 8] = [
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
];
const SECRET_ENV_KEY_SUFFIXES: [&str; 5] = ["_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_AUTH"];
const SECRET_ENV_KEY_PREFIXES: [&str; 1] = ["TN_MCP_"];
const MAX_TEMP_FILES: usize = 32;
const MAX_TEMP_FILES_BYTES: usize = 2 * 1024 * 1024;
const ALLOWED_TEMP_FILE_MODES: [&str; 2] = ["0600", "0644"];
const ALLOWED_TEMP_FILE_SCOPES: [&str; 2] = ["runtime", "workspace"];

const LAUNCHER_TEMPLATE: &str = r#"import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

CONFIG = json.loads(__TN_CONFIG_JSON__)
EVENT_PREFIX = "__TN_AI_EVT__ "
SECRET_PLACEHOLDER_RE = re.compile(r"\$\{(TASKNEXUS_AI_SECRET_\d+)\}")
STDERR_TAIL_LIMIT = 16 * 1024
SESSION_RETENTION_SECONDS = 7 * 86400
_WRITE_LOCK = threading.Lock()


def emit(event):
    line = EVENT_PREFIX + json.dumps(event, ensure_ascii=False) + "\n"
    with _WRITE_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def safe_segment(text):
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(text or "").strip())
    return cleaned.strip("._") or "default"


def build_effective_path(real_home):
    candidates = []
    explicit_modules_bin = (os.environ.get("TASKNEXUS_MODULES_BIN") or "").strip()
    if explicit_modules_bin:
        candidates.append(explicit_modules_bin)
    candidates.append(os.path.join(real_home, ".tasknexus", "modules", "bin"))
    if os.name != "nt":
        candidates.extend(["/opt/homebrew/bin", "/usr/local/bin"])
    current_parts = [part for part in (os.environ.get("PATH") or "").split(os.pathsep) if part]
    merged = []
    for item in candidates + current_parts:
        if item and item not in merged and (item in current_parts or os.path.isdir(item)):
            merged.append(item)
    return os.pathsep.join(merged)


def prune_old_sessions(parent_dir, keep_name):
    cutoff = time.time() - SESSION_RETENTION_SECONDS
    try:
        entries = os.listdir(parent_dir)
    except OSError:
        return
    for name in entries:
        if name == keep_name:
            continue
        target = os.path.join(parent_dir, name)
        try:
            if os.path.isdir(target) and os.path.getmtime(target) < cutoff:
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass


def main():
    real_home = os.path.expanduser("~")
    tn_root = os.path.join(real_home, ".tasknexus")
    session_dir_name = "s_" + safe_segment(CONFIG["session_id"])
    if CONFIG.get("home_mode") == "provider_auth":
        provider_segment = safe_segment(CONFIG.get("provider_key") or "default")
        session_home = os.path.join(tn_root, "ai-auth", provider_segment)
        os.makedirs(session_home, exist_ok=True)
    else:
        ws_sessions_root = os.path.join(tn_root, "ai-sessions", safe_segment(CONFIG["workspace_name"]))
        session_home = os.path.join(ws_sessions_root, session_dir_name)
        os.makedirs(session_home, exist_ok=True)
        prune_old_sessions(ws_sessions_root, session_dir_name)

    runtime_dir = os.path.join(tn_root, "ai-runtime", "run_" + safe_segment(CONFIG["run_id"]))
    os.makedirs(runtime_dir, exist_ok=True)
    if os.name == "posix":
        os.chmod(session_home, 0o700)
        os.chmod(runtime_dir, 0o700)

    if CONFIG.get("cwd_mode") == "session_sandbox":
        effective_cwd = os.path.join(os.getcwd(), session_dir_name)
        os.makedirs(effective_cwd, exist_ok=True)
    else:
        effective_cwd = os.getcwd()

    secrets_env = {
        key: value
        for key, value in os.environ.items()
        if key.startswith("TASKNEXUS_AI_SECRET_")
    }

    def expand(text):
        if text is None:
            return None
        replaced = str(text).replace("__TN_RUNTIME_DIR__", runtime_dir)
        return SECRET_PLACEHOLDER_RE.sub(lambda match: secrets_env.get(match.group(1), ""), replaced)

    proc = None
    stop_reason = None
    stderr_tail = bytearray()

    def terminate_proc(reason):
        nonlocal stop_reason
        if stop_reason is None:
            stop_reason = reason
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except OSError:
            pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.05)
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass

    def handle_signal(signum, frame):
        threading.Thread(target=terminate_proc, args=("cancelled",), daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)
    except (ValueError, OSError, AttributeError):
        pass

    created_workspace_files = []
    created_workspace_dirs = []
    workspace_backups = []
    effective_cwd_real = os.path.realpath(effective_cwd)

    try:
        for entry in CONFIG.get("temp_files") or []:
            rel_parts = entry["rel_path"].split("/")
            scope = entry.get("scope") or "runtime"
            if scope == "workspace":
                current_dir = effective_cwd
                for segment in rel_parts[:-1]:
                    next_dir = os.path.join(current_dir, segment)
                    if not os.path.exists(next_dir):
                        os.mkdir(next_dir)
                        created_workspace_dirs.append(next_dir)
                    current_dir = next_dir
                target_path = os.path.join(effective_cwd, *rel_parts)
                resolved_target = os.path.realpath(target_path)
                if resolved_target != effective_cwd_real and not resolved_target.startswith(effective_cwd_real + os.sep):
                    raise ValueError("工作区临时文件路径越界：" + entry["rel_path"])
                if os.path.exists(target_path):
                    with open(target_path, "rb") as existing_handle:
                        original_bytes = existing_handle.read()
                    original_mode = os.stat(target_path).st_mode & 0o777
                    workspace_backups.append((target_path, original_bytes, original_mode))
                else:
                    created_workspace_files.append(target_path)
            else:
                target_path = os.path.join(runtime_dir, *rel_parts)
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with open(target_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(expand(entry["content"]))
            if os.name == "posix":
                os.chmod(target_path, int(entry.get("mode") or "0600", 8))

        effective_path = build_effective_path(real_home)
        child_argv = [expand(item) for item in CONFIG["argv"]]
        exe_token = child_argv[0]
        if "/" in exe_token or os.sep in exe_token:
            resolved_exe = exe_token if os.path.isfile(exe_token) else None
        else:
            resolved_exe = shutil.which(exe_token, path=effective_path)
        if not resolved_exe:
            emit(
                {
                    "type": "error",
                    "message": "构建机未找到 CLI 可执行文件 "
                    + exe_token
                    + "，请确认已在构建机代理启用 AI 功能并同步对应模块制品。",
                }
            )
            emit({"type": "exit", "return_code": 127, "timed_out": False, "cancelled": False, "stderr_tail": ""})
            return

        if os.name == "nt" and resolved_exe.lower().endswith((".cmd", ".bat")):
            launch_argv = ["cmd", "/c", resolved_exe] + child_argv[1:]
        else:
            launch_argv = [resolved_exe] + child_argv[1:]

        child_env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("TASKNEXUS_AI_SECRET_")
        }
        child_env["PATH"] = effective_path
        child_env["HOME"] = session_home
        child_env["NO_COLOR"] = "1"
        child_env["TERM"] = "dumb"
        if os.name == "nt":
            child_env["USERPROFILE"] = session_home
        for key, value in (CONFIG.get("child_env") or {}).items():
            child_env[key] = expand(value)

        stdin_text = expand(CONFIG.get("stdin"))
        popen_kwargs = {
            "cwd": effective_cwd,
            "env": child_env,
            "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        else:
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

        proc = subprocess.Popen(launch_argv, **popen_kwargs)
        emit({"type": "started", "pid": proc.pid})

        def feed_stdin():
            try:
                proc.stdin.write(stdin_text.encode("utf-8", "replace"))
                proc.stdin.flush()
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        def pump(stream, kind):
            try:
                while True:
                    raw = stream.readline(4 * 1024 * 1024)
                    if not raw:
                        break
                    line_bytes = raw.rstrip(b"\r\n")
                    if kind == "stderr":
                        stderr_tail.extend(line_bytes + b"\n")
                        overflow = len(stderr_tail) - STDERR_TAIL_LIMIT
                        if overflow > 0:
                            del stderr_tail[:overflow]
                    emit({"type": kind, "line": line_bytes.decode("utf-8", "replace")})
            except OSError:
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        threads = [
            threading.Thread(target=pump, args=(proc.stdout, "stdout"), daemon=True),
            threading.Thread(target=pump, args=(proc.stderr, "stderr"), daemon=True),
        ]
        for thread in threads:
            thread.start()
        if stdin_text is not None:
            threading.Thread(target=feed_stdin, daemon=True).start()

        timeout = max(5, int(CONFIG.get("timeout_seconds") or 1800))
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                terminate_proc("timeout")
                break
            time.sleep(0.1)
        for thread in threads:
            thread.join(timeout=2.0)

        return_code = proc.poll()
        if return_code is None:
            return_code = -1
        tail_text = bytes(stderr_tail).decode("utf-8", "replace").rstrip("\n")
        emit(
            {
                "type": "exit",
                "return_code": return_code,
                "timed_out": stop_reason == "timeout",
                "cancelled": stop_reason == "cancelled",
                "stderr_tail": tail_text,
            }
        )
    finally:
        for file_path in reversed(created_workspace_files):
            try:
                if os.path.exists(file_path):
                    os.unlink(file_path)
            except OSError:
                pass
        for file_path, original_bytes, original_mode in reversed(workspace_backups):
            try:
                with open(file_path, "wb") as restore_handle:
                    restore_handle.write(original_bytes)
                if os.name == "posix":
                    os.chmod(file_path, original_mode)
            except OSError:
                pass
        for dir_path in reversed(created_workspace_dirs):
            try:
                os.rmdir(dir_path)
            except OSError:
                pass
        shutil.rmtree(runtime_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
"#;

const HTTP_PROBE_TEMPLATE: &str = r#"import json
import os
import re
import sys
import urllib.error
import urllib.request

CONFIG = json.loads(__TN_CONFIG_JSON__)
EVENT_PREFIX = "__TN_AI_EVT__ "
SECRET_PLACEHOLDER_RE = re.compile(r"\$\{(TASKNEXUS_AI_SECRET_\d+)\}")


def emit(event):
    sys.stdout.write(EVENT_PREFIX + json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    secrets_env = {
        key: value
        for key, value in os.environ.items()
        if key.startswith("TASKNEXUS_AI_SECRET_")
    }

    def expand(text):
        return SECRET_PLACEHOLDER_RE.sub(lambda match: secrets_env.get(match.group(1), ""), str(text))

    for key, value in CONFIG["proxy_env"].items():
        os.environ[key] = expand(value)
    for key in list(os.environ.keys()):
        if key.startswith("TASKNEXUS_AI_SECRET_"):
            del os.environ[key]

    url = expand(CONFIG["url"])
    headers = {key: expand(value) for key, value in CONFIG["headers"].items()}
    if not any(key.lower() == "user-agent" for key in headers):
        headers["User-Agent"] = "TaskNexus-AI"
    timeout = float(CONFIG["timeout_seconds"])
    http_request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(http_request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            emit({"type": "http_response", "ok": True, "status": int(response.status), "body": body, "error": ""})
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace").strip()[:500]
        except OSError:
            pass
        error = f"HTTP {exc.code}: {detail}" if detail else f"HTTP {exc.code}"
        emit({"type": "http_response", "ok": False, "status": int(exc.code), "body": "", "error": error})
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        emit({"type": "http_response", "ok": False, "status": 0, "body": "", "error": str(exc)})
    emit({"type": "exit", "return_code": 0, "timed_out": False, "cancelled": False, "stderr_tail": ""})


if __name__ == "__main__":
    main()
"#;

#[derive(Debug, Clone)]
pub struct ValidatedTempFile {
    pub rel_path: String,
    pub content: String,
    pub mode: String,
    pub scope: String,
}

#[derive(Debug, Clone)]
pub struct DispatchedStreamingTask {
    pub task_id: i64,
    pub inline_events: Vec<Value>,
}

#[derive(Debug, Clone)]
pub struct AgentCheckOutput {
    pub ok: bool,
    pub return_code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
    pub error: String,
}

#[derive(Debug, Clone)]
pub struct AgentHttpProbeOutput {
    pub ok: bool,
    pub status: i32,
    pub body: String,
    pub error: String,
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

pub fn parse_client_agent_target(target: &str) -> Result<Option<(i32, String)>, PluginError> {
    let clean = target.trim();
    if !clean.starts_with(CLIENT_AGENT_TARGET_PREFIX) {
        return Ok(None);
    }
    let remainder = &clean[CLIENT_AGENT_TARGET_PREFIX.len()..];
    let Some((raw_agent_id, raw_workspace)) = remainder.split_once(':') else {
        return Err(PluginError::bad_request(format!(
            "无效的客户端工作区执行目标：{clean}"
        )));
    };
    let workspace_name = raw_workspace.trim();
    if raw_agent_id.trim().is_empty() || workspace_name.is_empty() {
        return Err(PluginError::bad_request(format!(
            "无效的客户端工作区执行目标：{clean}"
        )));
    }
    let agent_id = raw_agent_id
        .trim()
        .parse::<i32>()
        .ok()
        .filter(|value| *value > 0)
        .ok_or_else(|| PluginError::bad_request(format!("无效的客户端代理 ID：{raw_agent_id}")))?;
    Ok(Some((agent_id, workspace_name.to_string())))
}

pub fn validate_transport_argv(argv: &[String]) -> Result<Vec<String>, PluginError> {
    if argv.is_empty() || argv[0].is_empty() {
        return Err(PluginError::bad_request("argv 必须是非空列表且首项不能为空。"));
    }
    for item in argv {
        if item.contains('\0') {
            return Err(PluginError::bad_request("argv 不能包含空字符。"));
        }
    }
    Ok(argv.to_vec())
}

pub fn validate_transport_env(
    env: &BTreeMap<String, String>,
) -> Result<BTreeMap<String, String>, PluginError> {
    let mut cleaned = BTreeMap::new();
    for (key, value) in env {
        if !is_valid_env_key_syntax(key) && !LOWERCASE_PROXY_ENV_KEYS.contains(&key.as_str()) {
            return Err(PluginError::bad_request(format!(
                "环境变量名不合法：'{key}'（必须匹配 ^[A-Z_][A-Z0-9_]*$）。"
            )));
        }
        if FORBIDDEN_ENV_KEYS.contains(&key.as_str())
            || FORBIDDEN_ENV_PREFIXES
                .iter()
                .any(|prefix| key.starts_with(prefix))
        {
            return Err(PluginError::bad_request(format!(
                "禁止设置环境变量：{key}。"
            )));
        }
        if value.contains('\0') {
            return Err(PluginError::bad_request(format!(
                "环境变量 {key} 的值不能包含空字符。"
            )));
        }
        cleaned.insert(key.clone(), value.clone());
    }
    Ok(cleaned)
}

pub fn validate_transport_temp_files(
    raw_files: &[Value],
) -> Result<Vec<ValidatedTempFile>, PluginError> {
    if raw_files.len() > MAX_TEMP_FILES {
        return Err(PluginError::bad_request(format!(
            "temp_files 最多 {MAX_TEMP_FILES} 个文件。"
        )));
    }
    let mut total_bytes = 0usize;
    let mut seen: HashSet<(String, String)> = HashSet::new();
    let mut result = Vec::with_capacity(raw_files.len());
    for item in raw_files {
        let object = item
            .as_object()
            .ok_or_else(|| PluginError::bad_request("temp_files 元素必须是对象。"))?;
        let scope = object
            .get("scope")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("runtime")
            .to_string();
        if !ALLOWED_TEMP_FILE_SCOPES.contains(&scope.as_str()) {
            return Err(PluginError::bad_request(format!(
                "temp_files.scope 仅支持 runtime 或 workspace：{scope}。"
            )));
        }
        let rel_path = object
            .get("rel_path")
            .and_then(Value::as_str)
            .unwrap_or("");
        if rel_path.is_empty()
            || rel_path.contains('\0')
            || rel_path.starts_with('/')
            || rel_path.contains('\\')
        {
            return Err(PluginError::bad_request(
                "temp_files.rel_path 必须是合法的相对 POSIX 路径。",
            ));
        }
        let parts: Vec<&str> = rel_path.split('/').collect();
        if parts.iter().any(|part| matches!(*part, "" | "." | "..")) {
            return Err(PluginError::bad_request(
                "temp_files.rel_path 不能包含空段、'.' 或 '..'。",
            ));
        }
        let normalized_path = parts.join("/");
        if !seen.insert((scope.clone(), normalized_path.clone())) {
            return Err(PluginError::bad_request(format!(
                "temp_files 路径重复：{normalized_path}。"
            )));
        }
        let content = object
            .get("content")
            .and_then(Value::as_str)
            .ok_or_else(|| {
                PluginError::bad_request(format!("temp_files[{normalized_path}] 内容必须是字符串。"))
            })?;
        if content.contains('\0') {
            return Err(PluginError::bad_request(format!(
                "temp_files[{normalized_path}] 内容不能包含空字符。"
            )));
        }
        total_bytes += content.len();
        if total_bytes > MAX_TEMP_FILES_BYTES {
            return Err(PluginError::bad_request(format!(
                "temp_files 总大小不能超过 {MAX_TEMP_FILES_BYTES} 字节。"
            )));
        }
        let mode = object
            .get("mode")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("0600")
            .to_string();
        if !ALLOWED_TEMP_FILE_MODES.contains(&mode.as_str()) {
            return Err(PluginError::bad_request(format!(
                "temp_files[{normalized_path}] 权限仅支持 0600 或 0644。"
            )));
        }
        result.push(ValidatedTempFile {
            rel_path: normalized_path,
            content: content.to_string(),
            mode,
            scope,
        });
    }
    Ok(result)
}

fn is_secret_token_char(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'_' | b'~' | b'+' | b'/' | b'=' | b'-')
}

fn is_pat_token_char(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-')
}

fn contains_secret_token(text: &str) -> bool {
    find_next_secret_token(text, 0).is_some()
}

fn find_next_secret_token(text: &str, from: usize) -> Option<(usize, usize)> {
    let bytes = text.as_bytes();
    let mut index = from;
    while index < bytes.len() {
        if text[index..].starts_with("Bearer ") {
            let mut token_start = index + "Bearer ".len();
            while token_start < bytes.len() && bytes[token_start].is_ascii_whitespace() {
                token_start += 1;
            }
            let mut token_end = token_start;
            while token_end < bytes.len() && is_secret_token_char(bytes[token_end]) {
                token_end += 1;
            }
            if token_end - token_start >= 8 {
                return Some((index, token_end));
            }
        }
        if text[index..].starts_with("tnpat_") {
            let token_start = index + "tnpat_".len();
            let mut token_end = token_start;
            while token_end < bytes.len() && is_pat_token_char(bytes[token_end]) {
                token_end += 1;
            }
            if token_end - token_start >= 8 {
                return Some((index, token_end));
            }
        }
        index += 1;
    }
    None
}

fn is_secret_env_entry(key: &str, value: &str) -> bool {
    if PROXY_ENV_KEYS.contains(&key) && value.contains('@') {
        return true;
    }
    let upper = key.to_ascii_uppercase();
    if SECRET_ENV_KEY_SUFFIXES
        .iter()
        .any(|suffix| upper.ends_with(suffix))
        || SECRET_ENV_KEY_PREFIXES
            .iter()
            .any(|prefix| upper.starts_with(prefix))
    {
        return true;
    }
    contains_secret_token(value)
}

struct SecretExtractor {
    dispatch_env: BTreeMap<String, String>,
    value_to_placeholder: HashMap<String, String>,
    counter: usize,
}

impl SecretExtractor {
    fn new() -> Self {
        Self {
            dispatch_env: BTreeMap::new(),
            value_to_placeholder: HashMap::new(),
            counter: 0,
        }
    }

    fn register(&mut self, secret_value: &str) -> String {
        if let Some(existing) = self.value_to_placeholder.get(secret_value) {
            return existing.clone();
        }
        let env_name = format!("TASKNEXUS_AI_SECRET_{}", self.counter);
        self.counter += 1;
        self.dispatch_env
            .insert(env_name.clone(), secret_value.to_string());
        let placeholder = format!("${{{env_name}}}");
        self.value_to_placeholder
            .insert(secret_value.to_string(), placeholder.clone());
        placeholder
    }

    fn scrub_text(&mut self, text: &str) -> String {
        let mut output = String::with_capacity(text.len());
        let mut cursor = 0;
        while let Some((start, end)) = find_next_secret_token(text, cursor) {
            output.push_str(&text[cursor..start]);
            let placeholder = self.register(&text[start..end]);
            output.push_str(&placeholder);
            cursor = end;
        }
        output.push_str(&text[cursor..]);
        output
    }

    fn scrub_temp_file_content(&mut self, rel_path: &str, content: &str) -> String {
        let mut next_content = content.to_string();
        if rel_path.ends_with(".json") {
            if let Ok(mut parsed) = serde_json::from_str::<Value>(content) {
                let mut changed = false;
                if let Some(servers) = parsed
                    .get_mut("mcpServers")
                    .and_then(Value::as_object_mut)
                {
                    for server in servers.values_mut() {
                        if let Some(headers) = server
                            .as_object_mut()
                            .and_then(|map| map.get_mut("headers"))
                            .and_then(Value::as_object_mut)
                        {
                            let keys: Vec<String> = headers.keys().cloned().collect();
                            for header_key in keys {
                                if let Some(header_value) = headers
                                    .get(&header_key)
                                    .and_then(Value::as_str)
                                    .filter(|value| !value.is_empty())
                                    .map(str::to_string)
                                {
                                    let placeholder = self.register(&header_value);
                                    headers.insert(header_key, Value::String(placeholder));
                                    changed = true;
                                }
                            }
                        }
                    }
                }
                if changed {
                    if let Ok(serialized) = serde_json::to_string(&parsed) {
                        next_content = serialized;
                    }
                }
            }
        }
        self.scrub_text(&next_content)
    }
}

pub fn build_client_agent_launcher(
    run_id: &str,
    session_id: &str,
    workspace_name: &str,
    provider_key: &str,
    argv: &[String],
    stdin: Option<&str>,
    env: &BTreeMap<String, String>,
    temp_files: &[ValidatedTempFile],
    timeout_seconds: i64,
    cwd_mode: &str,
    home_mode: &str,
) -> Result<(String, BTreeMap<String, String>), PluginError> {
    let mut extractor = SecretExtractor::new();
    let sanitized_argv: Vec<String> = argv
        .iter()
        .map(|item| extractor.scrub_text(item))
        .collect();
    let mut sanitized_env = Map::new();
    for (key, value) in env {
        let scrubbed = if !value.is_empty() && is_secret_env_entry(key, value) {
            extractor.register(value)
        } else {
            extractor.scrub_text(value)
        };
        sanitized_env.insert(key.clone(), Value::String(scrubbed));
    }
    let sanitized_temp_files: Vec<Value> = temp_files
        .iter()
        .map(|item| {
            json!({
                "rel_path": item.rel_path,
                "content": extractor.scrub_temp_file_content(&item.rel_path, &item.content),
                "mode": item.mode,
                "scope": item.scope
            })
        })
        .collect();
    let sanitized_stdin = stdin.map(|text| extractor.scrub_text(text));

    let payload = json!({
        "run_id": run_id,
        "session_id": if session_id.is_empty() { run_id } else { session_id },
        "workspace_name": if workspace_name.is_empty() { "default" } else { workspace_name },
        "provider_key": provider_key,
        "cwd_mode": if cwd_mode == "session_sandbox" { "session_sandbox" } else { "workspace" },
        "home_mode": if home_mode == "provider_auth" { "provider_auth" } else { "session" },
        "argv": sanitized_argv,
        "stdin": sanitized_stdin,
        "child_env": Value::Object(sanitized_env),
        "temp_files": sanitized_temp_files,
        "timeout_seconds": timeout_seconds.max(5)
    });
    let payload_json = serde_json::to_string(&payload)
        .map_err(|error| PluginError::internal(format!("序列化 launcher 配置失败：{error}")))?;
    let quoted_payload = serde_json::to_string(&payload_json)
        .map_err(|error| PluginError::internal(format!("转义 launcher 配置失败：{error}")))?;
    let launcher = LAUNCHER_TEMPLATE.replace("__TN_CONFIG_JSON__", &quoted_payload);
    Ok((launcher, extractor.dispatch_env))
}

pub fn build_client_agent_http_probe_launcher(
    url_text: &str,
    headers: &BTreeMap<String, String>,
    env: &BTreeMap<String, String>,
    timeout_seconds: i64,
) -> Result<(String, BTreeMap<String, String>), PluginError> {
    let clean_url = url_text.trim();
    if !(clean_url.starts_with("http://") || clean_url.starts_with("https://"))
        || clean_url
            .chars()
            .any(|character| matches!(character, '\r' | '\n' | '\0' | ' '))
    {
        return Err(PluginError::bad_request("模型探测请求 URL 无效。"));
    }
    let mut extractor = SecretExtractor::new();
    let mut sanitized_url = clean_url.to_string();
    let mut secret_values: Vec<String> = env
        .iter()
        .filter(|(key, value)| !value.is_empty() && is_secret_env_entry(key, value))
        .map(|(_, value)| value.clone())
        .collect();
    secret_values.sort_by(|left, right| right.len().cmp(&left.len()));
    secret_values.dedup();
    for secret_value in secret_values {
        if sanitized_url.contains(&secret_value) {
            let placeholder = extractor.register(&secret_value);
            sanitized_url = sanitized_url.replace(&secret_value, &placeholder);
        }
    }
    sanitized_url = extractor.scrub_text(&sanitized_url);

    let mut sanitized_headers = Map::new();
    for (raw_key, raw_value) in headers {
        let header_key = raw_key.trim();
        if header_key.is_empty()
            || header_key
                .chars()
                .any(|character| matches!(character, '\r' | '\n' | '\0' | ':'))
            || raw_value
                .chars()
                .any(|character| matches!(character, '\r' | '\n' | '\0'))
        {
            return Err(PluginError::bad_request(format!(
                "模型探测请求头不合法：'{header_key}'。"
            )));
        }
        let scrubbed = if raw_value.is_empty() {
            String::new()
        } else {
            extractor.register(raw_value)
        };
        sanitized_headers.insert(header_key.to_string(), Value::String(scrubbed));
    }

    let mut sanitized_proxy_env = Map::new();
    for (key, value) in env {
        if !PROXY_ENV_ALL_KEYS.contains(&key.as_str()) || value.is_empty() {
            continue;
        }
        let scrubbed = if is_secret_env_entry(key, value) {
            extractor.register(value)
        } else {
            extractor.scrub_text(value)
        };
        sanitized_proxy_env.insert(key.clone(), Value::String(scrubbed));
    }

    let payload = json!({
        "url": sanitized_url,
        "headers": Value::Object(sanitized_headers),
        "proxy_env": Value::Object(sanitized_proxy_env),
        "timeout_seconds": timeout_seconds.max(3)
    });
    let payload_json = serde_json::to_string(&payload)
        .map_err(|error| PluginError::internal(format!("序列化探测脚本配置失败：{error}")))?;
    let quoted_payload = serde_json::to_string(&payload_json)
        .map_err(|error| PluginError::internal(format!("转义探测脚本配置失败：{error}")))?;
    let launcher = HTTP_PROBE_TEMPLATE.replace("__TN_CONFIG_JSON__", &quoted_payload);
    Ok((launcher, extractor.dispatch_env))
}

fn is_iso_timestamp_prefix(token: &str) -> bool {
    let bytes = token.as_bytes();
    bytes.len() >= 19
        && bytes[0..4].iter().all(u8::is_ascii_digit)
        && bytes[4] == b'-'
        && bytes[5..7].iter().all(u8::is_ascii_digit)
        && bytes[7] == b'-'
        && bytes[8..10].iter().all(u8::is_ascii_digit)
        && bytes[10] == b'T'
}

fn strip_iso_timestamp_prefix(line: &str) -> &str {
    if line.starts_with('[') {
        if let Some(close_index) = line.find(']') {
            if is_iso_timestamp_prefix(&line[1..close_index]) {
                return line[close_index + 1..].trim_start();
            }
        }
        return line;
    }
    if let Some(space_index) = line.find(' ') {
        if is_iso_timestamp_prefix(&line[..space_index]) {
            return line[space_index + 1..].trim_start();
        }
    }
    line
}

pub fn parse_launcher_event_line(raw_line: &str) -> (Option<Value>, String) {
    let trimmed = strip_iso_timestamp_prefix(raw_line.trim_end_matches('\r'));
    if let Some(payload_text) = trimmed.strip_prefix(EVENT_FRAME_PREFIX) {
        if let Ok(event) = serde_json::from_str::<Value>(payload_text.trim()) {
            if event
                .get("type")
                .and_then(Value::as_str)
                .is_some_and(|event_type| !event_type.is_empty())
            {
                return (Some(event), String::new());
            }
        }
    }
    (None, trimmed.to_string())
}

pub async fn encrypt_secret_text(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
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
    let response = attach_internal_token(http_client.post(&url), internal_token)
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

pub async fn decrypt_secret_text(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    ciphertext: &str,
) -> Result<String, PluginError> {
    let trimmed = ciphertext.trim();
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Err(PluginError::internal("未配置宿主解密服务地址，无法解密密钥。"));
    }
    let url = format!("{trimmed_host}/_internal/host/crypto/decrypt");
    let response = attach_internal_token(http_client.post(&url), internal_token)
        .timeout(Duration::from_secs(5))
        .json(&json!({ "ciphertext": trimmed }))
        .send()
        .await
        .map_err(|error| PluginError::internal(format!("调用宿主解密接口失败：{error}")))?;
    if !response.status().is_success() {
        let status = response.status();
        let detail = response.text().await.unwrap_or_default();
        return Err(PluginError::internal(format!(
            "解密构建机密钥失败（HTTP {status}）：{detail}"
        )));
    }
    let body: Value = response
        .json()
        .await
        .map_err(|error| PluginError::internal(format!("解析宿主解密响应失败：{error}")))?;
    let plaintext = body
        .get("plaintext")
        .and_then(Value::as_str)
        .ok_or_else(|| PluginError::internal("宿主解密响应缺少 plaintext 字段。"))?;
    if plaintext.is_empty() {
        return Err(PluginError::internal("解密构建机密钥结果为空，已中止操作以防止覆盖现有密钥。"));
    }
    Ok(plaintext.to_string())
}

pub async fn decrypt_secret_batch(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    ciphertexts: &[String],
) -> Result<Vec<String>, PluginError> {
    let mut results = Vec::with_capacity(ciphertexts.len());
    for ciphertext in ciphertexts {
        let plaintext =
            decrypt_secret_text(http_client, host_url, internal_token, ciphertext).await?;
        results.push(plaintext);
    }
    Ok(results)
}

pub async fn fetch_vpn_status(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    client_agent_id: i32,
) -> Option<Value> {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return None;
    }
    let url = format!("{trimmed_host}/_internal/host/services/vpn.egress/call");
    let response = attach_internal_token(http_client.post(&url), internal_token)
        .timeout(Duration::from_secs(3))
        .json(&json!({
            "method": "status",
            "payload": { "client_agent_id": client_agent_id }
        }))
        .send()
        .await
        .ok()?;
    if !response.status().is_success() {
        return None;
    }
    response.json::<Value>().await.ok().filter(Value::is_object)
}

pub async fn check_vpn_healthy(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    client_agent_id: i32,
) -> Result<(), PluginError> {
    let Some(status_info) =
        fetch_vpn_status(http_client, host_url, internal_token, client_agent_id).await
    else {
        return Err(PluginError::service_unavailable(
            "vpn_unavailable",
            "VPN 插件未启用，无法使用 VPN 出口。",
        ));
    };
    if status_info.get("healthy").and_then(Value::as_bool) == Some(true) {
        return Ok(());
    }
    let detail = status_info
        .get("error")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let message = if detail.is_empty() {
        "构建机 VPN 不可用。".to_string()
    } else {
        format!("构建机 VPN 不可用：{detail}")
    };
    Err(PluginError::service_unavailable("vpn_unavailable", message))
}

pub async fn fetch_vpn_proxy_env(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    client_agent_id: i32,
) -> Result<BTreeMap<String, String>, PluginError> {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Err(PluginError::service_unavailable(
            "vpn_unavailable",
            "VPN 插件未启用，无法使用 VPN 出口。",
        ));
    }
    let url = format!("{trimmed_host}/_internal/host/services/vpn.egress/call");
    let response = attach_internal_token(http_client.post(&url), internal_token)
        .timeout(Duration::from_secs(5))
        .json(&json!({
            "method": "proxy_env",
            "payload": {
                "client_agent_id": client_agent_id,
                "for_task": false
            }
        }))
        .send()
        .await
        .map_err(|error| {
            PluginError::service_unavailable(
                "vpn_unavailable",
                format!("获取构建机 VPN 代理环境变量失败：{error}"),
            )
        })?;
    if !response.status().is_success() {
        return Err(PluginError::service_unavailable(
            "vpn_unavailable",
            format!(
                "获取构建机 VPN 代理环境变量失败（HTTP {}）。",
                response.status().as_u16()
            ),
        ));
    }
    let parsed: Value = response.json().await.map_err(|error| {
        PluginError::service_unavailable(
            "vpn_unavailable",
            format!("解析构建机 VPN 代理环境变量失败：{error}"),
        )
    })?;
    let mut proxy_env = BTreeMap::new();
    let source_map = parsed
        .get("environment")
        .and_then(Value::as_object)
        .or_else(|| parsed.as_object());
    if let Some(map) = source_map {
        for (key, value) in map {
            if let Some(text) = value.as_str().filter(|item| !item.is_empty()) {
                proxy_env.insert(key.clone(), text.to_string());
            }
        }
    }
    Ok(proxy_env)
}

pub async fn trigger_agent_modules_sync(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    client_agent_id: i64,
) -> bool {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return false;
    }
    let url = format!("{trimmed_host}/_internal/host/client-agents/{client_agent_id}/modules-sync");
    match attach_internal_token(http_client.post(&url), internal_token)
        .timeout(Duration::from_secs(5))
        .json(&json!({}))
        .send()
        .await
    {
        Ok(response) => response.status().is_success(),
        Err(_) => false,
    }
}

pub async fn dispatch_streaming_code_task(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    client_agent_id: i32,
    workspace_name: &str,
    workspace_id: Option<i64>,
    pipeline_id: &str,
    code_content: &str,
    dispatch_env: &BTreeMap<String, String>,
    timeout_seconds: i64,
) -> Result<DispatchedStreamingTask, PluginError> {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Err(PluginError::service_unavailable(
            "agent_unavailable",
            "未配置宿主地址，无法向构建机下发任务。",
        ));
    }
    let url =
        format!("{trimmed_host}/_internal/host/client-agents/{client_agent_id}/dispatch-streaming");
    let effective_timeout = (timeout_seconds + 60).max(30);
    let payload = json!({
        "workspace_name": workspace_name,
        "workspace_id": workspace_id,
        "pipeline_id": pipeline_id,
        "execution_mode": "code",
        "command": "[ai_cli_run]",
        "command_label": "[ai_cli_run]",
        "language": "python",
        "code_content": code_content,
        "code": {
            "language": "python",
            "content": code_content
        },
        "environment": dispatch_env,
        "timeout": effective_timeout
    });
    let response = attach_internal_token(http_client.post(&url), internal_token)
        .timeout(Duration::from_secs(30))
        .json(&payload)
        .send()
        .await
        .map_err(|error| {
            PluginError::service_unavailable(
                "agent_unavailable",
                format!("下发构建机本地 CLI 任务失败：{error}"),
            )
        })?;
    let status = response.status();
    let parsed: Value = response.json().await.unwrap_or_else(|_| json!({}));
    if !status.is_success() {
        let message = parsed
            .get("error")
            .or_else(|| parsed.get("detail"))
            .and_then(Value::as_str)
            .unwrap_or("下发构建机本地 CLI 任务失败。");
        return Err(match status.as_u16() {
            400 => PluginError::bad_request(message),
            404 => PluginError::not_found(message),
            409 => PluginError::service_unavailable("agent_offline", message),
            429 => PluginError::too_many_requests(message),
            _ => PluginError::service_unavailable("agent_unavailable", message),
        });
    }
    let task_id = parsed
        .get("task_id")
        .and_then(Value::as_i64)
        .ok_or_else(|| PluginError::internal("宿主派发流式任务响应缺少 task_id。"))?;
    let inline_events = parsed
        .get("events")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    Ok(DispatchedStreamingTask {
        task_id,
        inline_events,
    })
}

pub async fn cancel_remote_agent_task(
    pool: &PgPool,
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    client_agent_id: i32,
    agent_task_id: i64,
) -> bool {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if !trimmed_host.is_empty() {
        let cancel_url = format!(
            "{trimmed_host}/_internal/host/client-agents/{client_agent_id}/cancel-task"
        );
        if let Ok(response) = attach_internal_token(http_client.post(&cancel_url), internal_token)
            .timeout(Duration::from_secs(5))
            .json(&json!({ "task_id": agent_task_id }))
            .send()
            .await
        {
            if response.status().is_success() {
                return true;
            }
        }
    }
    sqlx::query(
        "UPDATE public.client_agents_agenttask
         SET status = 'CANCELLED', finished_at = COALESCE(finished_at, NOW())
         WHERE id = $1 AND status IN ('PENDING', 'DISPATCHED', 'RUNNING')",
    )
    .bind(agent_task_id)
    .execute(pool)
    .await
    .map(|result| result.rows_affected() > 0)
    .unwrap_or(false)
}

pub async fn invoke_auth_session_rpc(
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    client_agent_id: i32,
    action: &str,
    payload: &Value,
) -> Result<Value, PluginError> {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Err(PluginError::service_unavailable(
            "agent_unavailable",
            "未配置宿主地址，无法调用构建机认证会话接口。",
        ));
    }
    let mut body = payload.as_object().cloned().unwrap_or_default();
    body.insert("operation".to_string(), Value::String(action.to_string()));
    let request_body = Value::Object(body);

    let action_url = format!(
        "{trimmed_host}/_internal/host/client-agents/{client_agent_id}/auth-session/{action}"
    );
    let mut response = attach_internal_token(http_client.post(&action_url), internal_token)
        .timeout(Duration::from_secs(20))
        .json(&request_body)
        .send()
        .await
        .map_err(|error| {
            PluginError::service_unavailable(
                "agent_unavailable",
                format!("调用构建机认证会话接口失败：{error}"),
            )
        })?;
    if response.status().as_u16() == 404 {
        let base_url =
            format!("{trimmed_host}/_internal/host/client-agents/{client_agent_id}/auth-session");
        response = attach_internal_token(http_client.post(&base_url), internal_token)
            .timeout(Duration::from_secs(20))
            .json(&request_body)
            .send()
            .await
            .map_err(|error| {
                PluginError::service_unavailable(
                    "agent_unavailable",
                    format!("调用构建机认证会话接口失败：{error}"),
                )
            })?;
    }
    let status = response.status();
    let parsed: Value = response.json().await.unwrap_or_else(|_| json!({}));
    if status.is_success() {
        return Ok(parsed);
    }
    let message = parsed
        .get("error")
        .or_else(|| parsed.get("detail"))
        .and_then(Value::as_str)
        .unwrap_or("构建机认证会话操作失败。");
    Err(match status.as_u16() {
        400 => PluginError::bad_request(message),
        404 => PluginError::not_found(message),
        409 => PluginError::conflict("conflict", message),
        _ => PluginError::service_unavailable("agent_unavailable", message),
    })
}

async fn read_log_file_chunk(path: &Path, offset: u64) -> Option<(String, u64)> {
    let mut file = tokio::fs::File::open(path).await.ok()?;
    let metadata = file.metadata().await.ok()?;
    let file_size = metadata.len();
    if file_size <= offset {
        return Some((String::new(), offset));
    }
    file.seek(std::io::SeekFrom::Start(offset)).await.ok()?;
    let remaining = (file_size - offset) as usize;
    let mut buffer = vec![0u8; remaining.min(1024 * 1024)];
    let bytes_read = file.read(&mut buffer).await.ok()?;
    buffer.truncate(bytes_read);
    let text = String::from_utf8_lossy(&buffer).into_owned();
    Some((text, offset + bytes_read as u64))
}

pub async fn stream_agent_task_events(
    pool: &PgPool,
    agent_logs_dir: &Path,
    dispatched: &DispatchedStreamingTask,
    timeout_seconds: i64,
    event_sender: tokio::sync::mpsc::Sender<Value>,
) -> Result<(), PluginError> {
    if !dispatched.inline_events.is_empty() {
        let mut saw_exit = false;
        for event in &dispatched.inline_events {
            if event.get("type").and_then(Value::as_str) == Some("exit") {
                saw_exit = true;
            }
            if event_sender.send(event.clone()).await.is_err() {
                return Ok(());
            }
        }
        if !saw_exit {
            let _ = event_sender
                .send(json!({
                    "type": "exit",
                    "return_code": 0,
                    "timed_out": false,
                    "cancelled": false,
                    "stderr_tail": ""
                }))
                .await;
        }
        return Ok(());
    }

    let log_path = agent_logs_dir.join(format!("task_{}.log", dispatched.task_id));
    let mut file_offset = 0u64;
    let mut stdout_offset = 0usize;
    let mut line_buffer = String::new();
    let mut fallback_lines: Vec<String> = Vec::new();
    let mut saw_exit = false;
    let deadline = Instant::now() + Duration::from_secs((timeout_seconds + 90).max(60) as u64);

    loop {
        let mut progressed = false;
        if let Some((chunk, next_offset)) = read_log_file_chunk(&log_path, file_offset).await {
            if !chunk.is_empty() {
                file_offset = next_offset;
                progressed = true;
                line_buffer.push_str(&chunk);
                while let Some(newline_index) = line_buffer.find('\n') {
                    let raw_line: String = line_buffer.drain(..=newline_index).collect();
                    let clean_line = raw_line.trim_end_matches('\n');
                    let (maybe_event, leftover) = parse_launcher_event_line(clean_line);
                    if let Some(event) = maybe_event {
                        if event.get("type").and_then(Value::as_str) == Some("exit") {
                            saw_exit = true;
                        }
                        if event_sender.send(event).await.is_err() {
                            return Ok(());
                        }
                    } else if !leftover.is_empty() {
                        fallback_lines.push(leftover);
                        if fallback_lines.len() > 200 {
                            fallback_lines.drain(..fallback_lines.len() - 200);
                        }
                    }
                }
            }
        }

        let row = sqlx::query(
            "SELECT status, exit_code, COALESCE(stdout, '') AS stdout,
                    COALESCE(stderr, '') AS stderr, COALESCE(error_message, '') AS error_message
             FROM public.client_agents_agenttask
             WHERE id = $1
             LIMIT 1",
        )
        .bind(dispatched.task_id)
        .fetch_optional(pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询构建机任务状态失败：{error}")))?;

        let Some(record) = row else {
            if !saw_exit {
                let _ = event_sender
                    .send(json!({
                        "type": "exit",
                        "return_code": -1,
                        "timed_out": false,
                        "cancelled": false,
                        "stderr_tail": "构建机任务记录不存在。"
                    }))
                    .await;
            }
            return Ok(());
        };

        let task_status: String = record.try_get("status").unwrap_or_default();
        let exit_code: Option<i32> = record.try_get("exit_code").ok().flatten();
        let db_stdout: String = record.try_get("stdout").unwrap_or_default();
        let db_stderr: String = record.try_get("stderr").unwrap_or_default();
        let error_message: String = record.try_get("error_message").unwrap_or_default();

        if file_offset == 0 && db_stdout.len() > stdout_offset {
            let chunk = &db_stdout[stdout_offset..];
            stdout_offset = db_stdout.len();
            progressed = true;
            line_buffer.push_str(chunk);
            while let Some(newline_index) = line_buffer.find('\n') {
                let raw_line: String = line_buffer.drain(..=newline_index).collect();
                let clean_line = raw_line.trim_end_matches('\n');
                let (maybe_event, leftover) = parse_launcher_event_line(clean_line);
                if let Some(event) = maybe_event {
                    if event.get("type").and_then(Value::as_str) == Some("exit") {
                        saw_exit = true;
                    }
                    if event_sender.send(event).await.is_err() {
                        return Ok(());
                    }
                } else if !leftover.is_empty() {
                    fallback_lines.push(leftover);
                    if fallback_lines.len() > 200 {
                        fallback_lines.drain(..fallback_lines.len() - 200);
                    }
                }
            }
        }

        let is_terminal = matches!(
            task_status.to_ascii_uppercase().as_str(),
            "COMPLETED" | "FAILED" | "CANCELLED" | "TIMEOUT"
        );
        if is_terminal {
            if let Some((final_chunk, _)) = read_log_file_chunk(&log_path, file_offset).await {
                if !final_chunk.is_empty() {
                    line_buffer.push_str(&final_chunk);
                    while let Some(newline_index) = line_buffer.find('\n') {
                        let raw_line: String = line_buffer.drain(..=newline_index).collect();
                        let clean_line = raw_line.trim_end_matches('\n');
                        let (maybe_event, leftover) = parse_launcher_event_line(clean_line);
                        if let Some(event) = maybe_event {
                            if event.get("type").and_then(Value::as_str) == Some("exit") {
                                saw_exit = true;
                            }
                            if event_sender.send(event).await.is_err() {
                                return Ok(());
                            }
                        } else if !leftover.is_empty() {
                            fallback_lines.push(leftover);
                        }
                    }
                }
            }
            if !line_buffer.trim().is_empty() {
                let (maybe_event, leftover) = parse_launcher_event_line(&line_buffer);
                line_buffer.clear();
                if let Some(event) = maybe_event {
                    if event.get("type").and_then(Value::as_str) == Some("exit") {
                        saw_exit = true;
                    }
                    if event_sender.send(event).await.is_err() {
                        return Ok(());
                    }
                } else if !leftover.is_empty() {
                    fallback_lines.push(leftover);
                }
            }
            if !saw_exit {
                let upper = task_status.to_ascii_uppercase();
                let tail = if !error_message.trim().is_empty() {
                    error_message.trim().to_string()
                } else if !db_stderr.trim().is_empty() {
                    db_stderr.trim().to_string()
                } else {
                    let start = fallback_lines.len().saturating_sub(40);
                    fallback_lines[start..].join("\n").trim().to_string()
                };
                let _ = event_sender
                    .send(json!({
                        "type": "exit",
                        "return_code": exit_code.unwrap_or(-1),
                        "timed_out": upper == "TIMEOUT",
                        "cancelled": upper == "CANCELLED",
                        "stderr_tail": tail
                    }))
                    .await;
            }
            return Ok(());
        }

        if Instant::now() >= deadline {
            if !saw_exit {
                let _ = event_sender
                    .send(json!({
                        "type": "exit",
                        "return_code": -1,
                        "timed_out": true,
                        "cancelled": false,
                        "stderr_tail": "等待构建机任务输出超时。"
                    }))
                    .await;
            }
            return Ok(());
        }

        if !progressed {
            tokio::time::sleep(Duration::from_millis(150)).await;
        }
    }
}

pub async fn run_agent_check_command(
    pool: &PgPool,
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    agent_logs_dir: &Path,
    client_agent_id: i32,
    provider_key: &str,
    argv: &[String],
    home_mode: &str,
    env: &BTreeMap<String, String>,
    timeout_seconds: i64,
) -> Result<AgentCheckOutput, PluginError> {
    let clean_argv = validate_transport_argv(argv)?;
    let clean_env = validate_transport_env(env)?;
    let run_id = format!("check-{}", &uuid::Uuid::now_v7().simple().to_string()[..12]);
    let (code_content, dispatch_env) = build_client_agent_launcher(
        &run_id,
        &run_id,
        AI_SANDBOX_WORKSPACE,
        provider_key,
        &clean_argv,
        None,
        &clean_env,
        &[],
        timeout_seconds,
        "session_sandbox",
        home_mode,
    )?;
    let dispatched = dispatch_streaming_code_task(
        http_client,
        host_url,
        internal_token,
        client_agent_id,
        AI_SANDBOX_WORKSPACE,
        None,
        "",
        &code_content,
        &dispatch_env,
        timeout_seconds,
    )
    .await?;

    let mut stdout_lines = Vec::new();
    let mut stderr_lines = Vec::new();
    let mut errors = Vec::new();
    let mut return_code = None;
    let mut timed_out = false;
    let mut cancelled = false;

    let (event_sender, mut event_receiver) = tokio::sync::mpsc::channel::<Value>(64);
    let producer =
        stream_agent_task_events(pool, agent_logs_dir, &dispatched, timeout_seconds, event_sender);
    let consumer = async {
        while let Some(event) = event_receiver.recv().await {
            let event_type = event
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            match event_type.as_str() {
                "stdout" => {
                    if let Some(line) = event.get("line").and_then(Value::as_str) {
                        stdout_lines.push(line.to_string());
                    }
                }
                "stderr" => {
                    if let Some(line) = event.get("line").and_then(Value::as_str) {
                        stderr_lines.push(line.to_string());
                    }
                }
                "error" => {
                    if let Some(message) = event
                        .get("message")
                        .and_then(Value::as_str)
                        .filter(|text| !text.is_empty())
                    {
                        errors.push(message.to_string());
                    }
                }
                "exit" => {
                    return_code = event
                        .get("return_code")
                        .and_then(Value::as_i64)
                        .map(|value| value as i32);
                    timed_out = event
                        .get("timed_out")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    cancelled = event
                        .get("cancelled")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    if stderr_lines.is_empty() {
                        if let Some(tail) = event
                            .get("stderr_tail")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|text| !text.is_empty())
                        {
                            stderr_lines.push(tail.to_string());
                        }
                    }
                }
                _ => {}
            }
        }
    };
    let (producer_result, _) = tokio::join!(producer, consumer);
    producer_result?;

    let mut error_text = errors.join("\n");
    if timed_out && error_text.is_empty() {
        error_text = "检测命令执行超时。".to_string();
    } else if cancelled && error_text.is_empty() {
        error_text = "检测命令已取消。".to_string();
    }
    let ok = return_code == Some(0) && !timed_out && !cancelled && error_text.is_empty();
    Ok(AgentCheckOutput {
        ok,
        return_code,
        stdout: stdout_lines.join("\n"),
        stderr: stderr_lines.join("\n"),
        error: error_text,
    })
}

pub async fn run_agent_http_probe(
    pool: &PgPool,
    http_client: &reqwest::Client,
    host_url: &str,
    internal_token: &str,
    agent_logs_dir: &Path,
    client_agent_id: i32,
    url_text: &str,
    headers: &BTreeMap<String, String>,
    env: &BTreeMap<String, String>,
    timeout_seconds: i64,
) -> Result<AgentHttpProbeOutput, PluginError> {
    let clean_env = validate_transport_env(env)?;
    let effective_timeout = timeout_seconds.max(3);
    let (code_content, dispatch_env) = build_client_agent_http_probe_launcher(
        url_text,
        headers,
        &clean_env,
        effective_timeout,
    )?;
    let dispatched = dispatch_streaming_code_task(
        http_client,
        host_url,
        internal_token,
        client_agent_id,
        AI_SANDBOX_WORKSPACE,
        None,
        "",
        &code_content,
        &dispatch_env,
        effective_timeout,
    )
    .await?;

    let mut response_event: Option<Value> = None;
    let mut exit_error = String::new();
    let mut timed_out = false;
    let mut cancelled = false;

    let (event_sender, mut event_receiver) = tokio::sync::mpsc::channel::<Value>(32);
    let producer = stream_agent_task_events(
        pool,
        agent_logs_dir,
        &dispatched,
        effective_timeout,
        event_sender,
    );
    let consumer = async {
        while let Some(event) = event_receiver.recv().await {
            match event.get("type").and_then(Value::as_str) {
                Some("http_response") => {
                    response_event = Some(event);
                }
                Some("exit") => {
                    timed_out = event
                        .get("timed_out")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    cancelled = event
                        .get("cancelled")
                        .and_then(Value::as_bool)
                        .unwrap_or(false);
                    exit_error = event
                        .get("stderr_tail")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_string();
                }
                _ => {}
            }
        }
    };
    let (producer_result, _) = tokio::join!(producer, consumer);
    producer_result?;

    if let Some(event) = response_event {
        return Ok(AgentHttpProbeOutput {
            ok: event.get("ok").and_then(Value::as_bool).unwrap_or(false),
            status: event.get("status").and_then(Value::as_i64).unwrap_or(0) as i32,
            body: event
                .get("body")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            error: event
                .get("error")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
        });
    }
    let error = if timed_out {
        "构建机模型接口探测超时。".to_string()
    } else if cancelled {
        "构建机模型接口探测已取消。".to_string()
    } else if !exit_error.is_empty() {
        exit_error
    } else {
        "构建机模型接口探测未返回结果。".to_string()
    };
    Ok(AgentHttpProbeOutput {
        ok: false,
        status: 0,
        body: String::new(),
        error,
    })
}
