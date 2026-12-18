from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterator
from uuid import uuid4

from .base import (
    Transport,
    TransportError,
    check_result,
    validate_argv,
    validate_env,
    validate_temp_files,
)

CLIENT_AGENT_TARGET_PREFIX = "client_agent:"
EVENT_FRAME_PREFIX = "__TN_AI_EVT__ "
RUN_TASK_CACHE_PREFIX = "ai_run_agent_task:"
SECRET_ENV_KEY_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_AUTH")
SECRET_ENV_KEY_PREFIXES = ("TN_MCP_",)
PROXY_ENV_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"})
PROXY_ENV_ALL_KEYS = PROXY_ENV_KEYS | frozenset({"NO_PROXY", "no_proxy"})
SECRET_VALUE_PATTERN = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}|tnpat_[A-Za-z0-9_-]{8,})"
)
LOG_TIMESTAMP_PREFIX_RE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\]\s*"
)


def parse_client_agent_target(target: str) -> tuple[int, str] | None:
    clean = str(target or "").strip()
    if not clean.startswith(CLIENT_AGENT_TARGET_PREFIX):
        return None
    parts = clean.split(":", 2)
    if len(parts) != 3 or not parts[1].strip() or not parts[2].strip():
        raise TransportError(f"无效的客户端工作区执行目标：{clean}", status_code=400)
    try:
        agent_id = int(parts[1].strip())
    except ValueError as exc:
        raise TransportError(f"无效的客户端代理 ID：{parts[1]}", status_code=400) from exc
    return agent_id, parts[2].strip()


def _is_secret_env_entry(key: str, value: str) -> bool:
    if key in PROXY_ENV_KEYS and "@" in value:
        return True
    upper = key.upper()
    if upper.endswith(SECRET_ENV_KEY_SUFFIXES) or upper.startswith(SECRET_ENV_KEY_PREFIXES):
        return True
    return bool(SECRET_VALUE_PATTERN.search(value))


class _SecretExtractor:
    def __init__(self) -> None:
        self.dispatch_env: dict[str, str] = {}
        self._value_to_placeholder: dict[str, str] = {}
        self._counter = 0

    def register(self, value: str) -> str:
        if value in self._value_to_placeholder:
            return self._value_to_placeholder[value]
        env_name = f"TASKNEXUS_AI_SECRET_{self._counter}"
        self._counter += 1
        self.dispatch_env[env_name] = value
        placeholder = f"${{{env_name}}}"
        self._value_to_placeholder[value] = placeholder
        return placeholder

    def scrub_text(self, text: str) -> str:
        return SECRET_VALUE_PATTERN.sub(lambda match: self.register(match.group(0)), text)

    def scrub_temp_file_content(self, rel_path: str, content: str) -> str:
        if rel_path.endswith(".json"):
            try:
                parsed = json.loads(content)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("mcpServers"), dict):
                changed = False
                for server in parsed["mcpServers"].values():
                    headers = server.get("headers") if isinstance(server, dict) else None
                    if not isinstance(headers, dict):
                        continue
                    for header_key, header_val in list(headers.items()):
                        if isinstance(header_val, str) and header_val:
                            headers[header_key] = self.register(header_val)
                            changed = True
                if changed:
                    content = json.dumps(parsed, ensure_ascii=False)
        elif rel_path.endswith((".yaml", ".yml")):
            lines = content.splitlines(keepends=True)
            in_headers_indent: int | None = None
            rewritten: list[str] = []
            for raw_line in lines:
                stripped = raw_line.strip()
                indent = len(raw_line) - len(raw_line.lstrip(" "))
                if in_headers_indent is not None:
                    if stripped and indent <= in_headers_indent:
                        in_headers_indent = None
                    elif stripped and ":" in stripped:
                        prefix, value_part = raw_line.split(":", 1)
                        trailing = "\n" if raw_line.endswith("\n") else ""
                        raw_value = value_part.strip()
                        try:
                            decoded = json.loads(raw_value)
                        except ValueError:
                            decoded = None
                        if isinstance(decoded, str) and decoded:
                            placeholder = self.register(decoded)
                            rewritten.append(f"{prefix}: {json.dumps(placeholder, ensure_ascii=False)}{trailing}")
                            continue
                if stripped == "headers:":
                    in_headers_indent = indent
                rewritten.append(raw_line)
            content = "".join(rewritten)
        return self.scrub_text(content)


def build_client_agent_launcher(
    *,
    run_id: str,
    session_id: str,
    workspace_name: str,
    provider_key: str,
    argv: list[str],
    stdin: str | None,
    env: dict[str, str],
    temp_files: list[dict[str, str]],
    timeout_seconds: int,
    cwd_mode: str = "workspace",
    home_mode: str = "session",
) -> tuple[str, dict[str, str]]:
    extractor = _SecretExtractor()
    sanitized_argv = [extractor.scrub_text(item) for item in argv]
    sanitized_env: dict[str, str] = {}
    for key, value in env.items():
        if value and _is_secret_env_entry(key, value):
            sanitized_env[key] = extractor.register(value)
        else:
            sanitized_env[key] = extractor.scrub_text(value)
    sanitized_temp_files = [
        {
            "rel_path": item["rel_path"],
            "content": extractor.scrub_temp_file_content(item["rel_path"], item["content"]),
            "mode": item["mode"],
            "scope": item.get("scope") or "runtime",
        }
        for item in temp_files
    ]
    sanitized_stdin = extractor.scrub_text(stdin) if stdin is not None else None

    payload = {
        "run_id": str(run_id),
        "session_id": str(session_id or run_id),
        "workspace_name": str(workspace_name or "default"),
        "provider_key": str(provider_key or ""),
        "cwd_mode": "session_sandbox" if cwd_mode == "session_sandbox" else "workspace",
        "home_mode": "provider_auth" if home_mode == "provider_auth" else "session",
        "argv": sanitized_argv,
        "stdin": sanitized_stdin,
        "child_env": sanitized_env,
        "temp_files": sanitized_temp_files,
        "timeout_seconds": int(timeout_seconds),
    }
    payload_json = json.dumps(payload, ensure_ascii=False)
    launcher = _LAUNCHER_TEMPLATE.replace("__TN_CONFIG_JSON__", json.dumps(payload_json, ensure_ascii=True))
    return launcher, extractor.dispatch_env


def build_client_agent_http_probe_launcher(
    *,
    url: str,
    headers: dict[str, str],
    env: dict[str, str],
    timeout_seconds: int,
) -> tuple[str, dict[str, str]]:
    clean_url = str(url or "").strip()
    if not clean_url.startswith(("http://", "https://")) or any(ch in clean_url for ch in "\r\n\x00 "):
        raise TransportError("模型探测请求 URL 无效。", status_code=400)
    extractor = _SecretExtractor()
    sanitized_url = clean_url
    secret_values = sorted(
        {value for key, value in env.items() if value and _is_secret_env_entry(key, value)},
        key=len,
        reverse=True,
    )
    for secret_value in secret_values:
        if secret_value in sanitized_url:
            sanitized_url = sanitized_url.replace(secret_value, extractor.register(secret_value))
    sanitized_url = extractor.scrub_text(sanitized_url)

    sanitized_headers: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        header_key = str(raw_key or "").strip()
        header_value = str(raw_value or "")
        if not header_key or any(ch in header_key for ch in "\r\n\x00:") or any(ch in header_value for ch in "\r\n\x00"):
            raise TransportError(f"模型探测请求头不合法：{header_key!r}", status_code=400)
        sanitized_headers[header_key] = extractor.register(header_value) if header_value else ""

    sanitized_proxy_env: dict[str, str] = {}
    for key, value in env.items():
        if key not in PROXY_ENV_ALL_KEYS or not value:
            continue
        if _is_secret_env_entry(key, value):
            sanitized_proxy_env[key] = extractor.register(value)
        else:
            sanitized_proxy_env[key] = extractor.scrub_text(value)

    payload = {
        "url": sanitized_url,
        "headers": sanitized_headers,
        "proxy_env": sanitized_proxy_env,
        "timeout_seconds": max(3, int(timeout_seconds or 15)),
    }
    payload_json = json.dumps(payload, ensure_ascii=False)
    launcher = _HTTP_PROBE_TEMPLATE.replace("__TN_CONFIG_JSON__", json.dumps(payload_json, ensure_ascii=True))
    return launcher, extractor.dispatch_env


_LAUNCHER_TEMPLATE = r'''import json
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
'''


_HTTP_PROBE_TEMPLATE = r'''import json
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
'''


def _parse_event_line(raw_line: str) -> tuple[dict[str, Any] | None, str]:
    stripped = LOG_TIMESTAMP_PREFIX_RE.sub("", raw_line.rstrip("\r"))
    if stripped.startswith(EVENT_FRAME_PREFIX):
        payload_text = stripped[len(EVENT_FRAME_PREFIX):].strip()
        try:
            event = json.loads(payload_text)
        except ValueError:
            return None, stripped
        if isinstance(event, dict) and event.get("type"):
            return event, ""
    return None, stripped


class ClientAgentTransport(Transport):
    def __init__(
        self,
        agent_id: int,
        workspace_name: str,
        *,
        workspace_id: int | None = None,
        pipeline_id: str = "",
        session_id: int | str = "",
        provider_key: str = "",
        cwd_mode: str = "workspace",
        home_mode: str = "session",
    ) -> None:
        self.agent_id = int(agent_id)
        self.workspace_name = str(workspace_name).strip()
        self.workspace_id = int(workspace_id) if workspace_id not in (None, "") else None
        self.pipeline_id = str(pipeline_id or "")
        self.session_id = str(session_id or "")
        self.provider_key = str(provider_key or "")
        self.cwd_mode = "session_sandbox" if cwd_mode == "session_sandbox" else "workspace"
        self.home_mode = "provider_auth" if home_mode == "provider_auth" else "session"

    @staticmethod
    def _task_runner():
        from plugin_system.sdk.services import get_service

        service = get_service("client_agent.task_runner")
        if service is None:
            raise TransportError("客户端代理流式任务服务（client_agent.task_runner）未就绪。", status_code=503)
        return service

    @staticmethod
    def _auth_sessions():
        from plugin_system.sdk.services import get_service

        service = get_service("client_agent.auth_sessions")
        if service is None:
            raise TransportError("客户端代理远程登录服务（client_agent.auth_sessions）未就绪。", status_code=503)
        return service

    @staticmethod
    def _modules_service():
        from plugin_system.sdk.services import get_service

        service = get_service("client_agent.modules")
        if service is None:
            raise TransportError("客户端代理模块服务（client_agent.modules）未就绪。", status_code=503)
        return service

    @staticmethod
    def _cache_key(run_id: str) -> str:
        return f"{RUN_TASK_CACHE_PREFIX}{run_id}"

    def health(self) -> dict:
        info = self._modules_service().get_agent_info(self.agent_id)
        if info is None:
            return {"status": "offline", "error": "客户端代理不存在或已吊销。"}
        return {
            "status": "ok" if info.get("status") == "ONLINE" else "offline",
            "version": info.get("agent_version", ""),
        }

    def check(self, *, argv: list[str], home: str = "", env: dict[str, str] | None = None, timeout_seconds: int = 20) -> dict:
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        errors: list[str] = []
        return_code = None
        timed_out = False
        cancelled = False
        run_id = f"check-{uuid4().hex[:12]}"
        for event in self.run(
            run_id=run_id,
            argv=argv,
            stdin=None,
            cwd="",
            home=home,
            env=env or {},
            timeout_seconds=timeout_seconds,
        ):
            event_type = event.get("type")
            if event_type == "stdout":
                stdout_lines.append(str(event.get("line") or ""))
            elif event_type == "stderr":
                stderr_lines.append(str(event.get("line") or ""))
            elif event_type == "error":
                errors.append(str(event.get("message") or ""))
            elif event_type == "exit":
                return_code = event.get("return_code")
                timed_out = bool(event.get("timed_out"))
                cancelled = bool(event.get("cancelled"))
                tail = str(event.get("stderr_tail") or "").strip()
                if tail and not stderr_lines:
                    stderr_lines.append(tail)
        stdout_text = "\n".join(stdout_lines)
        stderr_text = "\n".join(stderr_lines)
        error_text = "\n".join(item for item in errors if item)
        if timed_out:
            error_text = error_text or "检测命令执行超时。"
        elif cancelled:
            error_text = error_text or "检测命令已取消。"
        ok = return_code == 0 and not timed_out and not cancelled and not error_text
        return check_result(ok, return_code, stdout_text, stderr_text, error_text)

    def http_get(
        self,
        *,
        url: str,
        headers: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        timeout_seconds: int = 15,
    ) -> dict:
        clean_env = validate_env(env)
        effective_timeout = max(3, int(timeout_seconds or 15))
        code_content, dispatch_env = build_client_agent_http_probe_launcher(
            url=url,
            headers=dict(headers or {}),
            env=clean_env,
            timeout_seconds=effective_timeout,
        )
        run_key = f"http-{uuid4().hex[:12]}"
        response_event: dict[str, Any] | None = None
        exit_error = ""
        timed_out = False
        cancelled = False
        for event in self._dispatch_launcher(
            run_key=run_key,
            code_content=code_content,
            dispatch_env=dispatch_env,
            timeout_seconds=effective_timeout,
        ):
            event_type = event.get("type")
            if event_type == "http_response":
                response_event = event
            elif event_type == "exit":
                timed_out = bool(event.get("timed_out"))
                cancelled = bool(event.get("cancelled"))
                exit_error = str(event.get("stderr_tail") or "").strip()
        if response_event is not None:
            return {
                "ok": bool(response_event.get("ok")),
                "status": int(response_event.get("status") or 0),
                "body": str(response_event.get("body") or ""),
                "error": str(response_event.get("error") or ""),
            }
        if timed_out:
            error = "构建机模型接口探测超时。"
        elif cancelled:
            error = "构建机模型接口探测已取消。"
        else:
            error = exit_error or "构建机模型接口探测未返回结果。"
        return {"ok": False, "status": 0, "body": "", "error": error}

    def _stream_task_events(
        self,
        *,
        run_key: str,
        agent_task_id: int,
        timeout_seconds: int,
    ) -> Iterator[dict]:
        from django.core.cache import cache

        task_runner = self._task_runner()
        cache.set(self._cache_key(run_key), agent_task_id, timeout_seconds + 600)

        line_buffer = ""
        fallback_lines: list[str] = []
        saw_exit = False
        reached_terminal = False
        eof_info: dict[str, Any] = {}

        try:
            for item in task_runner.iter_task_stream(agent_task_id, timeout_seconds=max(30, timeout_seconds)):
                item_type = item.get("type")
                if item_type == "chunk":
                    line_buffer += str(item.get("text") or "")
                    while "\n" in line_buffer:
                        raw_line, line_buffer = line_buffer.split("\n", 1)
                        event, leftover = _parse_event_line(raw_line)
                        if event is not None:
                            if event.get("type") == "exit":
                                saw_exit = True
                            yield event
                        elif leftover:
                            fallback_lines.append(leftover)
                            if len(fallback_lines) > 200:
                                fallback_lines = fallback_lines[-200:]
                elif item_type == "eof":
                    eof_info = item
                    reached_terminal = True
                    break

            if line_buffer.strip():
                event, leftover = _parse_event_line(line_buffer)
                if event is not None:
                    if event.get("type") == "exit":
                        saw_exit = True
                    yield event
                elif leftover:
                    fallback_lines.append(leftover)

            if not saw_exit:
                eof_status = str(eof_info.get("status") or "").upper()
                eof_error = str(eof_info.get("error") or "").strip()
                fallback_tail = "\n".join(fallback_lines[-40:]).strip()
                reached_terminal = True
                yield {
                    "type": "exit",
                    "return_code": eof_info.get("exit_code") if eof_info.get("exit_code") is not None else -1,
                    "timed_out": eof_status == "TIMEOUT",
                    "cancelled": eof_status == "CANCELLED",
                    "stderr_tail": eof_error or fallback_tail,
                }
            else:
                reached_terminal = True
        finally:
            if reached_terminal:
                cache.delete(self._cache_key(run_key))

    def _dispatch_launcher(
        self,
        *,
        run_key: str,
        code_content: str,
        dispatch_env: dict[str, str],
        timeout_seconds: int,
        on_task_dispatched: Callable[[int], None] | None = None,
    ) -> Iterator[dict]:
        task_runner = self._task_runner()
        try:
            dispatched = task_runner.dispatch_streaming_code_task(
                agent_id=self.agent_id,
                workspace_name=self.workspace_name,
                workspace_id=self.workspace_id,
                pipeline_id=self.pipeline_id,
                language="python",
                code_content=code_content,
                environment=dispatch_env,
                timeout=max(30, timeout_seconds + 60),
                command_label="[ai_cli_run]",
            )
        except Exception as exc:
            raise TransportError(f"下发构建机本地 CLI 任务失败：{exc}") from exc

        agent_task_id = int(dispatched["task_id"])
        if on_task_dispatched is not None:
            on_task_dispatched(agent_task_id)

        yield from self._stream_task_events(
            run_key=run_key,
            agent_task_id=agent_task_id,
            timeout_seconds=timeout_seconds,
        )

    def run(
        self,
        *,
        run_id: str,
        argv: list[str],
        stdin: str | None,
        cwd: str,
        home: str,
        env: dict[str, str],
        timeout_seconds: int,
        temp_files: list[dict] | None = None,
        on_task_dispatched: Callable[[int], None] | None = None,
    ) -> Iterator[dict]:
        run_key = str(run_id)
        clean_argv = validate_argv(argv)
        clean_env = validate_env(env)
        clean_temp_files = validate_temp_files(temp_files)
        effective_timeout = max(5, int(timeout_seconds or 1800))
        resolved_home_mode = "provider_auth" if (home == "provider_auth" or self.home_mode == "provider_auth") else "session"

        code_content, dispatch_env = build_client_agent_launcher(
            run_id=run_key,
            session_id=self.session_id or run_key,
            workspace_name=self.workspace_name,
            provider_key=self.provider_key,
            argv=clean_argv,
            stdin=stdin,
            env=clean_env,
            temp_files=clean_temp_files,
            timeout_seconds=effective_timeout,
            cwd_mode=self.cwd_mode,
            home_mode=resolved_home_mode,
        )
        yield from self._dispatch_launcher(
            run_key=run_key,
            code_content=code_content,
            dispatch_env=dispatch_env,
            timeout_seconds=effective_timeout,
            on_task_dispatched=on_task_dispatched,
        )

    def attach(
        self,
        *,
        run_id: str,
        agent_task_id: int,
        timeout_seconds: int,
    ) -> Iterator[dict]:
        effective_timeout = max(30, int(timeout_seconds or 1800))
        task_runner = self._task_runner()
        refresh_flag = getattr(task_runner, "refresh_task_stream_flag", None)
        if callable(refresh_flag):
            refresh_flag(int(agent_task_id), ttl_seconds=effective_timeout + 600)
        yield from self._stream_task_events(
            run_key=str(run_id),
            agent_task_id=int(agent_task_id),
            timeout_seconds=effective_timeout,
        )

    def get_task_stream_state(self, agent_task_id: int) -> dict[str, Any] | None:
        task_runner = self._task_runner()
        getter = getattr(task_runner, "get_task_stream_state", None)
        if not callable(getter):
            return None
        return getter(int(agent_task_id))

    def cancel(self, run_id: str, *, agent_task_id: int | None = None) -> bool:
        from django.core.cache import cache

        target_task_id = agent_task_id or cache.get(self._cache_key(str(run_id)))
        if not target_task_id:
            return False
        return bool(self._task_runner().cancel_task(int(target_task_id)))

    def start_auth_session(
        self,
        *,
        session_id: str,
        argv: list[str],
        home: str,
        env: dict[str, str],
        timeout_seconds: int = 300,
        use_pty: bool = True,
    ) -> dict:
        clean_argv = validate_argv(argv)
        clean_env = validate_env(env)
        provider_key = self.provider_key or "default"
        try:
            return self._auth_sessions().start(
                agent_id=self.agent_id,
                session_id=session_id,
                provider_key=provider_key,
                argv=clean_argv,
                env=clean_env,
                timeout_seconds=timeout_seconds,
            )
        except LookupError as exc:
            raise TransportError(str(exc), status_code=404) from exc
        except FileExistsError as exc:
            raise TransportError(str(exc), status_code=409) from exc
        except ValueError as exc:
            raise TransportError(str(exc), status_code=400) from exc
        except RuntimeError as exc:
            raise TransportError(str(exc), status_code=503) from exc

    def poll_auth_session(self, session_id: str, *, offset: int = 0) -> dict:
        try:
            return self._auth_sessions().poll(session_id, offset=offset)
        except LookupError as exc:
            raise TransportError(str(exc), status_code=404) from exc
        except RuntimeError as exc:
            raise TransportError(str(exc), status_code=503) from exc

    def send_auth_input(self, session_id: str, *, data: str) -> dict:
        try:
            return self._auth_sessions().send_input(session_id, data=data)
        except LookupError as exc:
            raise TransportError(str(exc), status_code=404) from exc
        except ValueError as exc:
            raise TransportError(str(exc), status_code=400) from exc
        except RuntimeError as exc:
            raise TransportError(str(exc), status_code=409) from exc

    def cancel_auth_session(self, session_id: str) -> bool:
        try:
            return bool(self._auth_sessions().cancel(session_id))
        except RuntimeError as exc:
            raise TransportError(str(exc), status_code=503) from exc
