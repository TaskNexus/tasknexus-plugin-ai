"""Transport 接口与公共校验（RUNTIME_CONTRACT.md 第 2 节）。

本包只依赖标准库和 requests，不导入 Django 或任何宿主模块，可以脱离宿主单独测试。
"""

from __future__ import annotations

import re
from typing import Iterator

# 与 runner/server.py 保持一致（runner/tests/test_transports.py 会校验两边相同）。
FORBIDDEN_ENV_KEYS = frozenset(
    {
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
    }
)
FORBIDDEN_ENV_PREFIXES = ("LD_", "DYLD_")
ENV_KEY_PATTERN = re.compile(r"[A-Z_][A-Z0-9_]*")
LOWERCASE_PROXY_ENV_KEYS = frozenset({"http_proxy", "https_proxy", "all_proxy", "no_proxy"})

MAX_LINE_BYTES = 4 * 1024 * 1024
STDERR_TAIL_BYTES = 16 * 1024
KILL_GRACE_SECONDS = 5.0
DEFAULT_CHECK_TIMEOUT_SECONDS = 20
MAX_TEMP_FILES = 32
MAX_TEMP_FILES_BYTES = 2 * 1024 * 1024
ALLOWED_TEMP_FILE_MODES = ("0600", "0644")
ALLOWED_TEMP_FILE_SCOPES = ("runtime", "workspace")
RUNTIME_TEMP_DIR_NAME = ".tn_runtime"


class TransportError(Exception):
    """连接失败、鉴权失败、请求被拒绝、5xx 等。message 为中文说明。"""

    def __init__(self, message: str = "", *, status_code: int | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class TransportBusy(TransportError):
    """并发已满（Runner 返回 429，或本地并发信号量已满）。"""


class Transport:
    """执行 CLI 的通道。run() 逐个产出 Runner 事件（started / stdout / stderr / exit / error）。"""

    def health(self) -> dict:
        raise NotImplementedError

    def check(self, *, argv: list[str], home: str, env: dict[str, str], timeout_seconds: int = 20) -> dict:
        """-> {"ok": bool, "return_code": int | None, "stdout": str, "stderr": str, "error": str}"""
        raise NotImplementedError

    def http_get(
        self,
        *,
        url: str,
        headers: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        timeout_seconds: int = 15,
    ) -> dict:
        raise NotImplementedError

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
        raise NotImplementedError

    def cancel(self, run_id: str) -> bool:
        raise NotImplementedError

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
        raise NotImplementedError

    def poll_auth_session(self, session_id: str, *, offset: int = 0) -> dict:
        raise NotImplementedError

    def send_auth_input(self, session_id: str, *, data: str) -> dict:
        raise NotImplementedError

    def cancel_auth_session(self, session_id: str) -> bool:
        raise NotImplementedError


def validate_env(env) -> dict[str, str]:
    """校验请求 env 的键名与取值，非法时抛 TransportError。"""
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise TransportError("env 必须是字典", status_code=400)
    result: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or (
            not ENV_KEY_PATTERN.fullmatch(key) and key not in LOWERCASE_PROXY_ENV_KEYS
        ):
            raise TransportError(f"环境变量名不合法：{key!r}（必须匹配 ^[A-Z_][A-Z0-9_]*$）", status_code=400)
        if key in FORBIDDEN_ENV_KEYS or key.startswith(FORBIDDEN_ENV_PREFIXES):
            raise TransportError(f"禁止设置环境变量：{key}", status_code=400)
        if not isinstance(value, str) or "\x00" in value:
            raise TransportError(f"环境变量 {key} 的值必须是字符串", status_code=400)
        result[key] = value
    return result


def validate_argv(argv) -> list[str]:
    if not isinstance(argv, (list, tuple)) or not argv:
        raise TransportError("argv 必须是非空列表", status_code=400)
    for item in argv:
        if not isinstance(item, str) or "\x00" in item:
            raise TransportError("argv 只能包含字符串", status_code=400)
    if not argv[0]:
        raise TransportError("argv[0] 不能为空", status_code=400)
    return list(argv)


def validate_temp_files(temp_files) -> list[dict[str, str]]:
    if temp_files is None:
        return []
    if not isinstance(temp_files, list):
        raise TransportError("temp_files 必须是列表", status_code=400)
    if len(temp_files) > MAX_TEMP_FILES:
        raise TransportError(f"temp_files 最多 {MAX_TEMP_FILES} 个文件", status_code=400)
    total_bytes = 0
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, str]] = []
    for item in temp_files:
        if not isinstance(item, dict):
            raise TransportError("temp_files 元素必须是字典", status_code=400)
        scope = str(item.get("scope") or "runtime").strip()
        if scope not in ALLOWED_TEMP_FILE_SCOPES:
            raise TransportError(f"temp_files.scope 仅支持 runtime 或 workspace：{scope}", status_code=400)
        rel_path = item.get("rel_path")
        if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path or rel_path.startswith("/") or "\\" in rel_path:
            raise TransportError("temp_files.rel_path 必须是合法的相对 POSIX 路径", status_code=400)
        parts = rel_path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise TransportError("temp_files.rel_path 不能包含空段、'.' 或 '..'", status_code=400)
        normalized = "/".join(parts)
        dedup_key = (scope, normalized)
        if dedup_key in seen:
            raise TransportError(f"temp_files 路径重复：{normalized}", status_code=400)
        seen.add(dedup_key)
        content = item.get("content")
        if not isinstance(content, str) or "\x00" in content:
            raise TransportError(f"temp_files[{normalized}] 内容必须是字符串", status_code=400)
        total_bytes += len(content.encode("utf-8"))
        if total_bytes > MAX_TEMP_FILES_BYTES:
            raise TransportError(f"temp_files 总大小不能超过 {MAX_TEMP_FILES_BYTES} 字节", status_code=400)
        mode = str(item.get("mode") or "0600").strip()
        if mode not in ALLOWED_TEMP_FILE_MODES:
            raise TransportError(f"temp_files[{normalized}] 权限仅支持 0600 或 0644", status_code=400)
        result.append({"rel_path": normalized, "content": content, "mode": mode, "scope": scope})
    return result


def check_result(ok: bool, return_code, stdout: str = "", stderr: str = "", error: str = "") -> dict:
    return {"ok": bool(ok), "return_code": return_code, "stdout": stdout, "stderr": stderr, "error": error}
