from __future__ import annotations

import json
import re
from typing import Any, Iterator

from .base import (
    Transport,
    TransportError,
    validate_argv,
    validate_env,
    validate_temp_files,
)

CLIENT_AGENT_TARGET_PREFIX = "client_agent:"
EVENT_FRAME_PREFIX = "__TN_AI_EVT__ "
RUN_TASK_CACHE_PREFIX = "ai_run_agent_task:"
SECRET_ENV_KEY_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_AUTH")
SECRET_ENV_KEY_PREFIXES = ("TN_MCP_",)
SECRET_VALUE_PATTERN = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}|sk-tn-[A-Za-z0-9_-]{8,}|tnpat_[A-Za-z0-9_-]{8,})"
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
    upper = key.upper()
    if upper.endswith(SECRET_ENV_KEY_SUFFIXES) or upper.startswith(SECRET_ENV_KEY_PREFIXES):
        return True
    if SECRET_VALUE_PATTERN.search(value):
        return True
    return False


class _SecretExtractor:
    def __init__(self) -> None:
        self.dispatch_env: dict[str, str] = {}
        self._value_to_placeholder: dict[str, str] = {}
        self._counter = 0

    def register(self, value: str) -> str:
        if value in self._value_to_placeholder:
            return self._value_to_placeholder[value]
        if value.startswith("sk-tn-") and "TASKNEXUS_AI_RELAY_TOKEN" not in self.dispatch_env:
            env_name = "TASKNEXUS_AI_RELAY_TOKEN"
        else:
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
                    if not isinstance(server, dict):
                        continue
                    headers = server.get("headers")
                    if not isinstance(headers, dict):
                        continue
                    for header_key, header_val in list(headers.items()):
                        if isinstance(header_val, str) and header_val:
                            headers[header_key] = self.register(header_val)
                            changed = True
                if changed:
                    content = json.dumps(parsed, ensure_ascii=False)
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
        }
        for item in temp_files
    ]
    sanitized_stdin = extractor.scrub_text(stdin) if stdin is not None else None

    payload = {
        "run_id": str(run_id),
        "session_id": str(session_id or run_id),
        "workspace_name": str(workspace_name or "default"),
        "provider_key": str(provider_key or ""),
        "argv": sanitized_argv,
        "stdin": sanitized_stdin,
        "child_env": sanitized_env,
        "temp_files": sanitized_temp_files,
        "timeout_seconds": int(timeout_seconds),
    }
    payload_json = json.dumps(payload, ensure_ascii=False)
    launcher = _LAUNCHER_TEMPLATE.replace("__TN_CONFIG_JSON__", json.dumps(payload_json, ensure_ascii=True))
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
SECRET_PLACEHOLDER_RE = re.compile(r"\$\{(TASKNEXUS_AI_RELAY_TOKEN|TASKNEXUS_AI_SECRET_\d+)\}")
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
    cli_root = os.path.join(real_home, ".tasknexus", "ai-cli")
    candidates = [
        os.path.join(cli_root, "bin"),
        os.path.join(cli_root, "node_modules", ".bin"),
        os.path.join(cli_root, "node", "bin"),
    ]
    if os.name == "nt":
        candidates.extend([
            os.path.join(cli_root, "node"),
            cli_root,
        ])
    else:
        candidates.extend(["/opt/homebrew/bin", "/usr/local/bin"])
    current_parts = [p for p in (os.environ.get("PATH") or "").split(os.pathsep) if p]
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


def configure_gemini_session_home(session_home):
    gemini_dir = os.path.join(session_home, ".gemini")
    os.makedirs(gemini_dir, exist_ok=True)
    settings_path = os.path.join(gemini_dir, "settings.json")
    data = {}
    if os.path.isfile(settings_path):
        try:
            with open(settings_path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
                if isinstance(loaded, dict):
                    data = loaded
        except (OSError, ValueError):
            data = {}
    general = data.get("general") if isinstance(data.get("general"), dict) else {}
    general["enableAutoUpdate"] = False
    general["enableAutoUpdateNotification"] = False
    data["general"] = general
    telemetry = data.get("telemetry") if isinstance(data.get("telemetry"), dict) else {}
    telemetry["enabled"] = False
    data["telemetry"] = telemetry
    security = data.get("security") if isinstance(data.get("security"), dict) else {}
    auth = security.get("auth") if isinstance(security.get("auth"), dict) else {}
    auth["selectedType"] = "gemini-api-key"
    security["auth"] = auth
    data["security"] = security
    with open(settings_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)


def configure_codex_session_home(session_home, base_url):
    clean_url = str(base_url or "").strip()
    if not clean_url:
        return
    codex_dir = os.path.join(session_home, ".codex")
    os.makedirs(codex_dir, exist_ok=True)
    config_path = os.path.join(codex_dir, "config.toml")
    lines = [
        'model_provider = "tasknexus"',
        "",
        "[model_providers.tasknexus]",
        'name = "TaskNexus AI Gateway"',
        f"base_url = {json.dumps(clean_url)}",
        'env_key = "CODEX_API_KEY"',
        'wire_api = "responses"',
        "supports_websockets = false",
        "",
    ]
    with open(config_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))


def main():
    real_home = os.path.expanduser("~")
    tn_root = os.path.join(real_home, ".tasknexus")
    ws_sessions_root = os.path.join(tn_root, "ai-sessions", safe_segment(CONFIG["workspace_name"]))
    session_dir_name = "s_" + safe_segment(CONFIG["session_id"])
    session_home = os.path.join(ws_sessions_root, session_dir_name)
    runtime_dir = os.path.join(tn_root, "ai-runtime", "run_" + safe_segment(CONFIG["run_id"]))
    os.makedirs(session_home, exist_ok=True)
    os.makedirs(runtime_dir, exist_ok=True)
    if os.name == "posix":
        os.chmod(session_home, 0o700)
        os.chmod(runtime_dir, 0o700)
    prune_old_sessions(ws_sessions_root, session_dir_name)
    if CONFIG.get("provider_key") == "gemini":
        configure_gemini_session_home(session_home)
    elif CONFIG.get("provider_key") == "codex":
        child_env_cfg = CONFIG.get("child_env") or {}
        configure_codex_session_home(session_home, child_env_cfg.get("OPENAI_BASE_URL", ""))

    secrets_env = {
        k: v
        for k, v in os.environ.items()
        if k == "TASKNEXUS_AI_RELAY_TOKEN" or k.startswith("TASKNEXUS_AI_SECRET_")
    }

    def expand(text):
        if text is None:
            return None
        replaced = str(text).replace("__TN_RUNTIME_DIR__", runtime_dir)
        return SECRET_PLACEHOLDER_RE.sub(lambda m: secrets_env.get(m.group(1), ""), replaced)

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

    try:
        for entry in CONFIG.get("temp_files") or []:
            rel_parts = entry["rel_path"].split("/")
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
                    + "，请先运行「平台 - 构建机 AI CLI 安装与更新」工作流完成安装。",
                }
            )
            emit({"type": "exit", "return_code": 127, "timed_out": False, "cancelled": False, "stderr_tail": ""})
            return

        if os.name == "nt" and resolved_exe.lower().endswith((".cmd", ".bat")):
            launch_argv = ["cmd", "/c", resolved_exe] + child_argv[1:]
        else:
            launch_argv = [resolved_exe] + child_argv[1:]

        child_env = {
            k: v
            for k, v in os.environ.items()
            if k != "TASKNEXUS_AI_RELAY_TOKEN" and not k.startswith("TASKNEXUS_AI_SECRET_")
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
            "cwd": os.getcwd(),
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

        timeout = max(30, int(CONFIG.get("timeout_seconds") or 1800))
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
        shutil.rmtree(runtime_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
'''


def _parse_event_line(raw_line: str) -> tuple[dict[str, Any] | None, str]:
    stripped = LOG_TIMESTAMP_PREFIX_RE.sub("", raw_line.rstrip("\r"))
    if stripped.startswith(EVENT_FRAME_PREFIX):
        payload_text = stripped[len(EVENT_FRAME_PREFIX) :].strip()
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
    ) -> None:
        self.agent_id = int(agent_id)
        self.workspace_name = str(workspace_name).strip()
        self.workspace_id = int(workspace_id) if workspace_id not in (None, "") else None
        self.pipeline_id = str(pipeline_id or "")
        self.session_id = str(session_id or "")
        self.provider_key = str(provider_key or "")

    @staticmethod
    def _task_runner():
        from plugin_system.sdk.services import get_service

        service = get_service("client_agent.task_runner")
        if service is None:
            raise TransportError("客户端代理流式任务服务（client_agent.task_runner）未就绪。", status_code=503)
        return service

    @staticmethod
    def _cache_key(run_id: str) -> str:
        return f"{RUN_TASK_CACHE_PREFIX}{run_id}"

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
    ) -> Iterator[dict]:
        from django.core.cache import cache

        run_key = str(run_id)
        clean_argv = validate_argv(argv)
        clean_env = validate_env(env)
        clean_temp_files = validate_temp_files(temp_files)
        effective_timeout = max(30, int(timeout_seconds or 1800))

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
        )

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
                timeout=effective_timeout + 60,
                command_label="[ai_cli_run]",
            )
        except Exception as exc:
            raise TransportError(f"下发构建机本地 CLI 任务失败：{exc}") from exc

        agent_task_id = int(dispatched["task_id"])
        cache.set(self._cache_key(run_key), agent_task_id, effective_timeout + 600)

        line_buffer = ""
        fallback_lines: list[str] = []
        saw_exit = False
        eof_info: dict[str, Any] = {}

        try:
            for item in task_runner.iter_task_stream(agent_task_id, timeout_seconds=effective_timeout):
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
                yield {
                    "type": "exit",
                    "return_code": eof_info.get("exit_code") if eof_info.get("exit_code") is not None else -1,
                    "timed_out": eof_status == "TIMEOUT",
                    "cancelled": eof_status == "CANCELLED",
                    "stderr_tail": eof_error or fallback_tail,
                }
        finally:
            cache.delete(self._cache_key(run_key))

    def cancel(self, run_id: str) -> bool:
        from django.core.cache import cache

        agent_task_id = cache.get(self._cache_key(str(run_id)))
        if not agent_task_id:
            return False
        return bool(self._task_runner().cancel_task(int(agent_task_id)))
