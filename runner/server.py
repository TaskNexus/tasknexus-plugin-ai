#!/usr/bin/env python3
"""TaskNexus AI Agent Runner。

只依赖 Python 标准库，仅支持 POSIX（Linux 容器）。
协议与安全规则见 tasknexus-plugin-ai/docs/RUNTIME_CONTRACT.md 第 3 节。

启动：      RUNNER_TOKEN=... python3 server.py
健康检查：  python3 server.py --healthcheck
"""

from __future__ import annotations

import errno
import hmac
import json
import logging
import os
import queue
import re
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

if os.name == "posix":
    import fcntl
    import pty
    import termios
else:
    fcntl = None
    pty = None
    termios = None

VERSION = "2.0.0"
LOGGER = logging.getLogger("tasknexus_runner")

DEFAULT_BIND = "0.0.0.0:8790"
DEFAULT_ALLOWED_EXECUTABLES = ("claude", "codex", "gemini", "cursor-agent", "kiro-cli", "codebuddy", "dsh", "agy")
DEFAULT_ALLOWED_WORKDIRS = ("/data/workspaces",)
DEFAULT_ALLOWED_HOMES = ("/data/home",)
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_MAX_TIMEOUT_SECONDS = 7200
DEFAULT_RUN_AS_UID = 10001
DEFAULT_RUN_AS_GID = 10001
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
DEFAULT_SHELL = "/bin/bash"
DEFAULT_ENABLE_PATH_ISOLATION = True
LANDLOCK_CONFIG_ENV = "_TN_LANDLOCK_CONFIG"
RUNNER_DIR = os.path.dirname(os.path.realpath(__file__))
LANDLOCK_EXEC_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "landlock_exec.py")
DEFAULT_LANDLOCK_RO_PATHS = (
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/etc",
    "/proc",
    "/sys",
    "/opt/cursor-agent",
)
DEFAULT_LANDLOCK_RW_FILES = (
    "/dev/null",
    "/dev/zero",
    "/dev/urandom",
    "/dev/random",
    "/dev/tty",
)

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
        LANDLOCK_CONFIG_ENV,
    }
)
FORBIDDEN_ENV_PREFIXES = ("LD_", "DYLD_")
ENV_KEY_PATTERN = re.compile(r"[A-Z_][A-Z0-9_]*")
RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
CANCEL_PATH_PATTERN = re.compile(r"/runs/([^/]+)/cancel")
AUTH_SESSION_PATH_PATTERN = re.compile(r"/auth/sessions/([^/]+)")
AUTH_SESSION_INPUT_PATH_PATTERN = re.compile(r"/auth/sessions/([^/]+)/input")
AUTH_SESSION_CANCEL_PATH_PATTERN = re.compile(r"/auth/sessions/([^/]+)/cancel")
AUTH_FORBIDDEN_ENV_KEYS = frozenset({"BROWSER"})

MAX_LINE_BYTES = 4 * 1024 * 1024
STDERR_TAIL_BYTES = 16 * 1024
KILL_GRACE_SECONDS = 5.0
CHECK_DEFAULT_TIMEOUT_SECONDS = 20
CHECK_MAX_TIMEOUT_SECONDS = 120
CHECK_OUTPUT_LIMIT = 64 * 1024
AUTH_SESSION_MAX_CONCURRENCY = 8
AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS = 300
AUTH_SESSION_MAX_TIMEOUT_SECONDS = 600
AUTH_SESSION_RETENTION_SECONDS = 120.0
AUTH_SESSION_MAX_OUTPUT_CHARS = 256 * 1024
AUTH_SESSION_MAX_INPUT_BYTES = 4 * 1024
AUTH_PTY_ROWS = 40
AUTH_PTY_COLS = 240
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_ARGV_ITEMS = 1024
MAX_TEMP_FILES = 32
MAX_TEMP_FILES_BYTES = 2 * 1024 * 1024
ALLOWED_TEMP_FILE_MODES = {"0600": 0o600, "0644": 0o644}
RUNTIME_TEMP_DIR_NAME = ".tn_runtime"
EXIT_DRAIN_SECONDS = 2.0
SOCKET_TIMEOUT_SECONDS = 120


# --------------------------------------------------------------------------- 配置


@dataclass
class RunnerConfig:
    token: str
    host: str = "0.0.0.0"
    port: int = 8790
    allowed_executables: tuple = DEFAULT_ALLOWED_EXECUTABLES
    allowed_workdirs: tuple = DEFAULT_ALLOWED_WORKDIRS
    allowed_homes: tuple = DEFAULT_ALLOWED_HOMES
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    max_timeout_seconds: int = DEFAULT_MAX_TIMEOUT_SECONDS
    run_as_uid: int = DEFAULT_RUN_AS_UID
    run_as_gid: int = DEFAULT_RUN_AS_GID
    path: str = DEFAULT_PATH
    shell: str = DEFAULT_SHELL
    kill_grace_seconds: float = KILL_GRACE_SECONDS
    max_line_bytes: int = MAX_LINE_BYTES
    enable_path_isolation: bool = DEFAULT_ENABLE_PATH_ISOLATION
    landlock_ro_paths: tuple = ()
    landlock_rw_paths: tuple = ()

    def validate(self) -> None:
        if not isinstance(self.token, str) or not self.token.strip():
            raise ValueError("RUNNER_TOKEN 未设置或为空，拒绝启动")
        if self.run_as_uid == 0 or self.run_as_gid == 0:
            raise ValueError("RUNNER_RUN_AS_UID / RUNNER_RUN_AS_GID 不能为 0（CLI 不允许以 root 运行）")
        for root in (
            tuple(self.allowed_workdirs)
            + tuple(self.allowed_homes)
            + tuple(self.landlock_ro_paths)
            + tuple(self.landlock_rw_paths)
        ):
            if not os.path.isabs(root):
                raise ValueError(f"白名单目录必须是绝对路径：{root}")
        if self.max_concurrency < 1:
            raise ValueError("RUNNER_MAX_CONCURRENCY 必须大于 0")
        if self.max_timeout_seconds <= 0:
            raise ValueError("RUNNER_MAX_TIMEOUT_SECONDS 必须大于 0")


def parse_bind(value: str) -> tuple[str, int]:
    value = (value or "").strip()
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port_text = rest[1:] if rest.startswith(":") else ""
    else:
        host, sep, port_text = value.rpartition(":")
        if not sep:
            raise ValueError(f"RUNNER_BIND 格式应为 host:port：{value}")
    try:
        port = int(port_text)
    except ValueError:
        raise ValueError(f"RUNNER_BIND 端口不合法：{value}") from None
    if not 0 <= port <= 65535:
        raise ValueError(f"RUNNER_BIND 端口不合法：{value}")
    return host or "0.0.0.0", port


def _env_list(environ, name: str, default: tuple) -> tuple:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return tuple(default)
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _env_int(environ, name: str, default: int) -> int:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        raise ValueError(f"{name} 必须是整数：{raw}") from None


def _env_bool(environ, name: str, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} 必须是布尔值：{raw}")


def load_config(environ=None) -> RunnerConfig:
    environ = os.environ if environ is None else environ
    host, port = parse_bind(environ.get("RUNNER_BIND") or DEFAULT_BIND)
    config = RunnerConfig(
        token=(environ.get("RUNNER_TOKEN") or "").strip(),
        host=host,
        port=port,
        allowed_executables=_env_list(environ, "RUNNER_ALLOWED_EXECUTABLES", DEFAULT_ALLOWED_EXECUTABLES),
        allowed_workdirs=_env_list(environ, "RUNNER_ALLOWED_WORKDIRS", DEFAULT_ALLOWED_WORKDIRS),
        allowed_homes=_env_list(environ, "RUNNER_ALLOWED_HOMES", DEFAULT_ALLOWED_HOMES),
        max_concurrency=_env_int(environ, "RUNNER_MAX_CONCURRENCY", DEFAULT_MAX_CONCURRENCY),
        max_timeout_seconds=_env_int(environ, "RUNNER_MAX_TIMEOUT_SECONDS", DEFAULT_MAX_TIMEOUT_SECONDS),
        run_as_uid=_env_int(environ, "RUNNER_RUN_AS_UID", DEFAULT_RUN_AS_UID),
        run_as_gid=_env_int(environ, "RUNNER_RUN_AS_GID", DEFAULT_RUN_AS_GID),
        path=(environ.get("RUNNER_PATH") or DEFAULT_PATH).strip(),
        shell=(environ.get("RUNNER_SHELL") or DEFAULT_SHELL).strip(),
        enable_path_isolation=_env_bool(environ, "RUNNER_ENABLE_PATH_ISOLATION", DEFAULT_ENABLE_PATH_ISOLATION),
        landlock_ro_paths=_env_list(environ, "RUNNER_LANDLOCK_RO_PATHS", ()),
        landlock_rw_paths=_env_list(environ, "RUNNER_LANDLOCK_RW_PATHS", ()),
    )
    config.validate()
    return config


# --------------------------------------------------------------------------- 请求校验


class RequestError(Exception):
    """进程启动前的请求错误，以 JSON {"error": ...} 返回。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class ExecutableNotFound(RequestError):
    """可执行文件在白名单内，但在 Runner 中不存在。"""

    def __init__(self, message: str):
        super().__init__(400, message)


def _short(value, limit: int = 80) -> str:
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _is_clean_text(value) -> bool:
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def validate_run_id(value) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not RUN_ID_PATTERN.fullmatch(value):
        raise RequestError(400, "run_id 不合法（1-128 位字母、数字或 ._:-）")
    return value


def validate_argv(value) -> list:
    if not isinstance(value, list) or not value:
        raise RequestError(400, "argv 必须是非空数组")
    if len(value) > MAX_ARGV_ITEMS:
        raise RequestError(400, f"argv 最多 {MAX_ARGV_ITEMS} 项")
    for item in value:
        if not _is_clean_text(item):
            raise RequestError(400, "argv 只能包含字符串（不能含 NUL）")
    if not value[0]:
        raise RequestError(400, "argv[0] 不能为空")
    return list(value)


def validate_stdin(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise RequestError(400, "stdin 必须是字符串或 null")
    return value


def validate_env(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise RequestError(400, "env 必须是对象")
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or not ENV_KEY_PATTERN.fullmatch(key):
            raise RequestError(400, f"环境变量名不合法：{_short(key)}（必须匹配 ^[A-Z_][A-Z0-9_]*$）")
        if key in FORBIDDEN_ENV_KEYS or key.startswith(FORBIDDEN_ENV_PREFIXES):
            raise RequestError(400, f"禁止设置环境变量：{key}")
        if not _is_clean_text(item):
            raise RequestError(400, f"环境变量 {key} 的值必须是字符串（不能含 NUL）")
        result[key] = item
    return result


def validate_timeout(value, default: float, maximum: float) -> float:
    if value is None:
        return float(min(default, maximum))
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise RequestError(400, "timeout_seconds 必须是正数")
    return float(min(value, maximum))


def validate_temp_files(value) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise RequestError(400, "temp_files 必须是数组")
    if len(value) > MAX_TEMP_FILES:
        raise RequestError(400, f"temp_files 最多 {MAX_TEMP_FILES} 个文件")
    total_bytes = 0
    result: list[dict] = []
    seen_paths: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise RequestError(400, "temp_files 元素必须是对象")
        rel_path = item.get("rel_path")
        if not _is_clean_text(rel_path) or not rel_path or rel_path.startswith("/") or "\\" in rel_path:
            raise RequestError(400, "temp_files.rel_path 必须是合法的相对 POSIX 路径")
        parts = rel_path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise RequestError(400, "temp_files.rel_path 不能包含空段、'.' 或 '..'")
        normalized_rel = "/".join(parts)
        if normalized_rel in seen_paths:
            raise RequestError(400, f"temp_files 路径重复：{normalized_rel}")
        seen_paths.add(normalized_rel)
        content = item.get("content")
        if not _is_clean_text(content):
            raise RequestError(400, f"temp_files[{normalized_rel}] 内容必须是字符串（不能含 NUL）")
        encoded = content.encode("utf-8")
        total_bytes += len(encoded)
        if total_bytes > MAX_TEMP_FILES_BYTES:
            raise RequestError(400, f"temp_files 总大小不能超过 {MAX_TEMP_FILES_BYTES} 字节")
        raw_mode = str(item.get("mode") or "0600").strip()
        if raw_mode not in ALLOWED_TEMP_FILE_MODES:
            raise RequestError(400, f"temp_files[{normalized_rel}] 权限仅支持 0600 或 0644")
        result.append({"rel_path": normalized_rel, "parts": tuple(parts), "content": encoded, "mode": ALLOWED_TEMP_FILE_MODES[raw_mode]})
    return result


def prepare_temp_files(cwd: str, run_id: str, temp_files: list[dict], owner) -> str | None:
    if not temp_files:
        return None
    runtime_root = os.path.join(cwd, RUNTIME_TEMP_DIR_NAME)
    run_dir = os.path.join(runtime_root, run_id)
    try:
        os.makedirs(runtime_root, mode=0o755, exist_ok=True)
        if owner is not None:
            os.chown(runtime_root, owner[0], owner[1])
        os.makedirs(run_dir, mode=0o700, exist_ok=True)
        if owner is not None:
            os.chown(run_dir, owner[0], owner[1])
        os.chmod(run_dir, 0o700)
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        for entry in temp_files:
            target_path = os.path.join(run_dir, *entry["parts"])
            parent_dir = os.path.dirname(target_path)
            if parent_dir != run_dir:
                os.makedirs(parent_dir, mode=0o700, exist_ok=True)
                if owner is not None:
                    os.chown(parent_dir, owner[0], owner[1])
            file_fd = os.open(target_path, open_flags, entry["mode"])
            try:
                os.write(file_fd, entry["content"])
                if owner is not None:
                    os.fchown(file_fd, owner[0], owner[1])
                os.fchmod(file_fd, entry["mode"])
            finally:
                os.close(file_fd)
    except OSError as exc:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise RequestError(400, f"无法准备临时运行时文件：{exc.strerror or exc}") from None
    return run_dir


def cleanup_temp_files(run_dir: str | None) -> None:
    if not run_dir:
        return
    shutil.rmtree(run_dir, ignore_errors=True)
    parent_dir = os.path.dirname(run_dir)
    if os.path.basename(parent_dir) == RUNTIME_TEMP_DIR_NAME:
        try:
            os.rmdir(parent_dir)
        except OSError:
            pass


def resolve_executable(argv0: str, config: RunnerConfig) -> str:
    """校验 argv[0] 并返回要执行的绝对路径。"""
    if "/" in argv0:
        if not os.path.isabs(argv0):
            raise RequestError(400, "可执行文件必须是白名单中的名字或绝对路径")
        candidate = os.path.normpath(argv0)
        allowed = {os.path.normpath(item) for item in config.allowed_executables if item.startswith("/")}
        if candidate not in allowed:
            raise RequestError(400, f"可执行文件不在白名单中：{_short(argv0)}")
        if not (os.path.isfile(candidate) and os.access(candidate, os.X_OK)):
            raise ExecutableNotFound(f"可执行文件不存在：{candidate}")
        return candidate
    names = {item for item in config.allowed_executables if "/" not in item}
    if argv0 not in names:
        raise RequestError(400, f"可执行文件不在白名单中：{_short(argv0)}")
    found = shutil.which(argv0, path=config.path)
    if not found:
        raise ExecutableNotFound(f"在 RUNNER_PATH 中找不到可执行文件：{argv0}")
    return os.path.abspath(found)


def resolve_allowed_dir(value, roots, label: str, allow_root: bool) -> tuple[str, tuple]:
    """realpath 后校验路径位于某个白名单根目录下，返回 (根目录 realpath, 相对路径各级)。"""
    if not _is_clean_text(value) or not value:
        raise RequestError(400, f"{label} 必须是非空字符串")
    if not os.path.isabs(value):
        raise RequestError(400, f"{label} 必须是绝对路径")
    real = os.path.realpath(value)
    for root in roots:
        root_real = os.path.realpath(root)
        if real == root_real:
            if allow_root:
                return root_real, ()
            continue
        prefix = root_real.rstrip("/") + "/"
        if real.startswith(prefix):
            return root_real, tuple(part for part in real[len(prefix):].split("/") if part)
    raise RequestError(400, f"{label} 不在允许的目录内：{_short(value)}")


def prepare_directory(root_real: str, parts: tuple, owner, private: bool, label: str) -> str:
    """在根目录下逐级创建目录（不跟随符号链接）。

    新建的目录属主设为 owner；private=True 时最终目录强制为 700 且属主为 owner。
    """
    path = os.path.join(root_real, *parts) if parts else root_real
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(root_real, flags)
    except OSError as exc:
        raise RequestError(400, f"{label} 根目录不可用：{root_real}（{exc.strerror}）") from None
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            try:
                os.mkdir(part, 0o700 if (private and last) else 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            else:
                if owner is not None:
                    os.chown(part, owner[0], owner[1], dir_fd=fd, follow_symlinks=False)
            next_fd = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        if private:
            info = os.fstat(fd)
            if owner is not None and (info.st_uid, info.st_gid) != tuple(owner):
                os.fchown(fd, owner[0], owner[1])
            if stat.S_IMODE(info.st_mode) != 0o700:
                os.fchmod(fd, 0o700)
    except OSError as exc:
        raise RequestError(400, f"无法准备 {label} 目录 {path}：{exc.strerror or exc}") from None
    finally:
        os.close(fd)
    return path


def build_child_env(config: RunnerConfig, home: str, cwd: str, extra: dict) -> dict:
    env = {
        "PATH": config.path,
        "HOME": home,
        "USER": "agent",
        "LOGNAME": "agent",
        "SHELL": config.shell,
        "TMPDIR": cwd,
        "TMP": cwd,
        "TEMP": cwd,
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
    }
    env.update(extra)
    return env


def validate_auth_env(value) -> dict:
    result = validate_env(value)
    for key in result:
        if key in AUTH_FORBIDDEN_ENV_KEYS:
            raise RequestError(400, f"认证会话禁止设置环境变量：{key}")
    return result


def build_auth_child_env(config: RunnerConfig, home: str, extra: dict) -> dict:
    env = {
        "PATH": config.path,
        "HOME": home,
        "USER": "agent",
        "LOGNAME": "agent",
        "SHELL": config.shell,
        "TMPDIR": home,
        "TMP": home,
        "TEMP": home,
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
        "NO_COLOR": "1",
        "NO_OPEN_BROWSER": "1",
        "NO_BROWSER": "true",
        "BROWSER": "/bin/true",
    }
    env.update(extra)
    return env


def _is_within_directory(candidate: str, root: str) -> bool:
    candidate_real = os.path.realpath(candidate)
    root_real = os.path.realpath(root)
    return candidate_real == root_real or candidate_real.startswith(root_real.rstrip("/") + "/")


def build_landlock_policy(config: RunnerConfig, home: str, cwd: str, executable: str, extra_rw_files: tuple = ()):
    if not config.enable_path_isolation:
        return None
    ro_dirs = list(DEFAULT_LANDLOCK_RO_PATHS)
    ro_dirs.extend(config.landlock_ro_paths)
    for binary_path in (executable, os.path.realpath(executable), sys.executable, os.path.realpath(sys.executable)):
        parent_dir = os.path.dirname(os.path.abspath(binary_path))
        if parent_dir and not _is_within_directory(parent_dir, RUNNER_DIR):
            ro_dirs.append(parent_dir)
    rw_dirs = [home, cwd, *config.landlock_rw_paths]
    rw_files = [*DEFAULT_LANDLOCK_RW_FILES, *extra_rw_files]
    return {
        "ro_dirs": ro_dirs,
        "rw_dirs": rw_dirs,
        "rw_files": rw_files,
    }


# --------------------------------------------------------------------------- 子进程


def read_line(stream, limit: int):
    """读取一行并去掉行尾换行。返回 (bytes, truncated)；EOF 返回 (None, False)。"""
    chunk = stream.readline(limit + 1)
    if not chunk:
        return None, False
    truncated = False
    if chunk.endswith(b"\n"):
        line = chunk[:-1]
    elif len(chunk) > limit:
        line = chunk[:limit]
        truncated = True
        while True:
            rest = stream.readline(65536)
            if not rest or rest.endswith(b"\n"):
                break
    else:
        line = chunk
    if line.endswith(b"\r"):
        line = line[:-1]
    return line, truncated


class ManagedProcess:
    """以独立会话（进程组）运行的子进程：读 stdout/stderr、写 stdin、终止整个进程组。"""

    def __init__(
        self,
        *,
        argv,
        executable,
        cwd,
        env,
        stdin_text,
        run_as,
        kill_grace_seconds,
        max_line_bytes,
        label,
        landlock_policy=None,
    ):
        self.argv = argv
        self.executable = executable
        self.cwd = cwd
        self.env = env
        self.stdin_text = stdin_text
        self.run_as = run_as
        self.kill_grace_seconds = kill_grace_seconds
        self.max_line_bytes = max_line_bytes
        self.label = label
        self.landlock_policy = landlock_policy
        self.events: queue.Queue = queue.Queue()
        self.proc = None
        self.stop_reason = None
        self._lock = threading.Lock()
        self._tail = bytearray()
        self._tail_lock = threading.Lock()

    def start(self) -> None:
        if self.landlock_policy is not None:
            child_env = dict(self.env)
            child_env[LANDLOCK_CONFIG_ENV] = json.dumps(
                self.landlock_policy,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            exec_executable = sys.executable
            exec_argv = [sys.executable, LANDLOCK_EXEC_PATH, self.executable, *self.argv]
        else:
            child_env = self.env
            exec_executable = self.executable
            exec_argv = self.argv
        kwargs = {
            "executable": exec_executable,
            "cwd": self.cwd,
            "env": child_env,
            "stdin": subprocess.PIPE if self.stdin_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "start_new_session": True,
            "close_fds": True,
        }
        if self.run_as is not None:
            kwargs.update(user=self.run_as[0], group=self.run_as[1], extra_groups=[])
        self.proc = subprocess.Popen(exec_argv, **kwargs)
        for stream, kind in ((self.proc.stdout, "stdout"), (self.proc.stderr, "stderr")):
            threading.Thread(target=self._pump, args=(stream, kind), daemon=True, name=f"{kind}-{self.label}").start()
        if self.stdin_text is not None:
            threading.Thread(target=self._feed_stdin, daemon=True, name=f"stdin-{self.label}").start()

    def _pump(self, stream, kind: str) -> None:
        try:
            while True:
                line, truncated = read_line(stream, self.max_line_bytes)
                if line is None:
                    break
                if truncated:
                    LOGGER.warning("%s %s 单行超过 %d 字节，已截断", self.label, kind, self.max_line_bytes)
                if kind == "stderr":
                    self._append_tail(line)
                self.events.put((kind, line.decode("utf-8", "replace")))
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            self.events.put(("eof", kind))

    def _feed_stdin(self) -> None:
        pipe = self.proc.stdin
        try:
            pipe.write(self.stdin_text.encode("utf-8", "replace"))
            pipe.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def _append_tail(self, line: bytes) -> None:
        with self._tail_lock:
            self._tail += line + b"\n"
            overflow = len(self._tail) - STDERR_TAIL_BYTES
            if overflow > 0:
                del self._tail[:overflow]

    def stderr_tail(self) -> str:
        with self._tail_lock:
            return bytes(self._tail).decode("utf-8", "replace").rstrip("\n")

    def signal_group(self, sig) -> None:
        if self.proc is None:
            return
        try:
            os.killpg(self.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def terminate(self, reason: str) -> bool:
        """SIGTERM 整个进程组，宽限期后 SIGKILL。只有第一次调用生效。"""
        with self._lock:
            if self.stop_reason is not None:
                return False
            self.stop_reason = reason
        LOGGER.info("%s 终止进程组 reason=%s", self.label, reason)
        threading.Thread(target=self._kill_sequence, daemon=True, name=f"kill-{self.label}").start()
        return True

    def _kill_sequence(self) -> None:
        self.signal_group(signal.SIGTERM)
        deadline = time.monotonic() + self.kill_grace_seconds
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return
            time.sleep(0.05)
        if self.proc.poll() is None:
            LOGGER.warning("%s SIGTERM 后 %.1f 秒仍未退出，发送 SIGKILL", self.label, self.kill_grace_seconds)
            self.signal_group(signal.SIGKILL)

    def wait_exit(self, timeout: float):
        deadline = time.monotonic() + timeout
        while self.proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.proc.returncode

    def drive(self, deadline, emit):
        """在调用线程中转发输出，直到进程退出；处理超时与断开。返回退出码。

        emit(kind, text) 返回 False 表示客户端已断开。
        """
        eof_count = 0
        exited_at = None
        while True:
            now = time.monotonic()
            if exited_at is None and self.proc.poll() is not None:
                exited_at = now
                # 主进程已退出：清理进程组里残留的子进程
                self.signal_group(signal.SIGKILL)
            if exited_at is not None:
                if eof_count >= 2 or now - exited_at >= EXIT_DRAIN_SECONDS:
                    break
            elif deadline is not None and now >= deadline:
                self.terminate("timeout")
            try:
                kind, payload = self.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "eof":
                eof_count += 1
            elif kind == "disconnected":
                self.terminate("disconnected")
            elif not emit(kind, payload):
                self.terminate("disconnected")
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind in ("stdout", "stderr"):
                emit(kind, payload)
        return self.proc.returncode


# --------------------------------------------------------------------------- 运行登记


class RunRecord:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.process = None
        self._pending_reason = None
        self._lock = threading.Lock()

    def attach(self, process: ManagedProcess) -> None:
        with self._lock:
            self.process = process
            pending = self._pending_reason
        if pending:
            process.terminate(pending)

    def stop(self, reason: str) -> bool:
        with self._lock:
            process = self.process
            if process is None:
                self._pending_reason = self._pending_reason or reason
                return True
        if process.proc.poll() is not None:
            return False
        process.terminate(reason)
        return True


class RunRegistry:
    def __init__(self, config: RunnerConfig):
        self._config = config
        self._lock = threading.Lock()
        self._runs: dict = {}
        self._closing = False

    def reserve(self, run_id: str) -> RunRecord:
        with self._lock:
            if self._closing:
                raise RequestError(503, "Runner 正在关闭")
            if run_id in self._runs:
                raise RequestError(409, f"run_id {run_id} 正在运行")
            if len(self._runs) >= self._config.max_concurrency:
                raise RequestError(429, f"Runner 并发已满（最多 {self._config.max_concurrency} 个）")
            record = RunRecord(run_id)
            self._runs[run_id] = record
            return record

    def release(self, record: RunRecord) -> None:
        with self._lock:
            if self._runs.get(record.run_id) is record:
                del self._runs[record.run_id]

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            record = self._runs.get(run_id)
        if record is None:
            return False
        return record.stop("cancelled")

    def active_count(self) -> int:
        with self._lock:
            return len(self._runs)

    def close_and_stop_all(self) -> None:
        with self._lock:
            self._closing = True
            records = list(self._runs.values())
        for record in records:
            record.stop("shutdown")


def _attach_controlling_tty() -> None:
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass


class AuthSession:
    def __init__(
        self,
        *,
        session_id: str,
        argv: list,
        executable: str,
        home: str,
        env: dict,
        timeout_seconds: float,
        use_pty: bool,
        run_as,
        config: RunnerConfig,
    ):
        self.session_id = session_id
        self.argv = argv
        self.executable = executable
        self.home = home
        self.env = env
        self.timeout_seconds = timeout_seconds
        self.use_pty = use_pty
        self.run_as = run_as
        self.config = config
        self.proc = None
        self.master_fd: int | None = None
        self.status = "running"
        self.return_code: int | None = None
        self.error = ""
        self.stop_reason: str | None = None
        self.started_at = time.monotonic()
        self.finished_at: float | None = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._output = ""
        self._base_offset = 0

    def start(self) -> int:
        slave_fd = None
        extra_rw_files: tuple = ()
        if self.use_pty:
            master_fd, slave_fd = pty.openpty()
            self.master_fd = master_fd
            try:
                slave_name = os.ttyname(slave_fd)
                if self.run_as is not None:
                    os.chown(slave_name, self.run_as[0], self.run_as[1])
                os.chmod(slave_name, 0o600)
                winsize = struct.pack("HHHH", AUTH_PTY_ROWS, AUTH_PTY_COLS, 0, 0)
                fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, winsize)
                extra_rw_files = (slave_name,)
            except OSError:
                os.close(slave_fd)
                os.close(master_fd)
                self.master_fd = None
                raise

        landlock_policy = build_landlock_policy(self.config, self.home, self.home, self.executable, extra_rw_files)
        if landlock_policy is not None:
            child_env = dict(self.env)
            child_env[LANDLOCK_CONFIG_ENV] = json.dumps(
                landlock_policy,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            exec_executable = sys.executable
            exec_argv = [sys.executable, LANDLOCK_EXEC_PATH, self.executable, *self.argv]
        else:
            child_env = self.env
            exec_executable = self.executable
            exec_argv = self.argv

        kwargs: dict = {
            "executable": exec_executable,
            "cwd": self.home,
            "env": child_env,
            "start_new_session": True,
            "close_fds": True,
        }
        if self.use_pty:
            kwargs["stdin"] = slave_fd
            kwargs["stdout"] = slave_fd
            kwargs["stderr"] = slave_fd
            if landlock_policy is None:
                kwargs["preexec_fn"] = _attach_controlling_tty
        else:
            kwargs["stdin"] = subprocess.PIPE
            kwargs["stdout"] = subprocess.PIPE
            kwargs["stderr"] = subprocess.STDOUT
        if self.run_as is not None:
            kwargs.update(user=self.run_as[0], group=self.run_as[1], extra_groups=[])

        try:
            self.proc = subprocess.Popen(exec_argv, **kwargs)
        except Exception:
            if slave_fd is not None:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass
            if self.master_fd is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
                self.master_fd = None
            raise
        if slave_fd is not None:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        threading.Thread(target=self._run_loop, daemon=True, name=f"auth-{self.session_id}").start()
        return self.proc.pid

    def _append_output(self, chunk: bytes) -> None:
        if not chunk:
            return
        text = chunk.decode("utf-8", "replace")
        with self._lock:
            self._output += text
            overflow = len(self._output) - AUTH_SESSION_MAX_OUTPUT_CHARS
            if overflow > 0:
                self._output = self._output[overflow:]
                self._base_offset += overflow

    def _read_fd(self) -> int | None:
        if self.use_pty:
            return self.master_fd
        if self.proc is not None and self.proc.stdout is not None:
            return self.proc.stdout.fileno()
        return None

    def _signal_group(self, sig) -> None:
        if self.proc is None:
            return
        try:
            os.killpg(self.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _kill_sequence(self) -> None:
        self._signal_group(signal.SIGTERM)
        deadline = time.monotonic() + self.config.kill_grace_seconds
        while time.monotonic() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                return
            time.sleep(0.05)
        if self.proc is not None and self.proc.poll() is None:
            self._signal_group(signal.SIGKILL)

    def terminate(self, reason: str) -> bool:
        with self._lock:
            if self.status != "running" or self.stop_reason is not None:
                return False
            self.stop_reason = reason
        threading.Thread(target=self._kill_sequence, daemon=True, name=f"auth-kill-{self.session_id}").start()
        return True

    def write_input(self, text: str) -> None:
        with self._lock:
            if self.status != "running":
                raise RequestError(409, "登录会话已结束，无法发送输入")
        encoded = text.encode("utf-8")
        if len(encoded) > AUTH_SESSION_MAX_INPUT_BYTES:
            raise RequestError(400, f"输入内容不能超过 {AUTH_SESSION_MAX_INPUT_BYTES} 字节")
        with self._write_lock:
            if self.use_pty:
                fd = self.master_fd
                if fd is None:
                    raise RequestError(409, "登录会话终端已关闭")
                view = memoryview(encoded)
                written = 0
                while written < len(encoded):
                    try:
                        count = os.write(fd, view[written:])
                    except OSError as exc:
                        raise RequestError(409, f"写入登录会话失败：{exc.strerror or exc}") from None
                    if count <= 0:
                        raise RequestError(409, "写入登录会话失败")
                    written += count
            else:
                pipe = self.proc.stdin if self.proc is not None else None
                if pipe is None:
                    raise RequestError(409, "登录会话输入管道已关闭")
                try:
                    pipe.write(encoded)
                    pipe.flush()
                except (OSError, ValueError) as exc:
                    raise RequestError(409, f"写入登录会话失败：{exc}") from None

    def snapshot(self, offset: int = 0) -> dict:
        with self._lock:
            clean_offset = max(0, offset)
            total_end = self._base_offset + len(self._output)
            relative = max(0, clean_offset - self._base_offset)
            chunk = self._output[relative:]
            return {
                "session_id": self.session_id,
                "status": self.status,
                "output_chunk": chunk,
                "next_offset": total_end,
                "return_code": self.return_code,
                "error": self.error,
            }

    def is_expired(self, now: float) -> bool:
        with self._lock:
            return self.finished_at is not None and (now - self.finished_at) >= AUTH_SESSION_RETENTION_SECONDS

    def _run_loop(self) -> None:
        deadline = self.started_at + self.timeout_seconds
        exited_at: float | None = None
        eof = False
        read_fd = self._read_fd()
        try:
            while True:
                now = time.monotonic()
                if exited_at is None and self.proc.poll() is not None:
                    exited_at = now
                    self._signal_group(signal.SIGKILL)
                if exited_at is not None:
                    if eof or (now - exited_at) >= EXIT_DRAIN_SECONDS:
                        break
                elif now >= deadline:
                    self.terminate("timeout")
                if read_fd is None or eof:
                    time.sleep(0.05)
                    continue
                try:
                    readable, _, _ = select.select([read_fd], [], [], 0.1)
                except (OSError, ValueError):
                    eof = True
                    continue
                if not readable:
                    continue
                try:
                    data = os.read(read_fd, 4096)
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        eof = True
                        continue
                    eof = True
                    continue
                if not data:
                    eof = True
                    continue
                self._append_output(data)
        finally:
            return_code = self.proc.poll()
            if return_code is None:
                try:
                    return_code = self.proc.wait(timeout=self.config.kill_grace_seconds + 1)
                except subprocess.TimeoutExpired:
                    self._signal_group(signal.SIGKILL)
                    return_code = self.proc.poll()
            if self.master_fd is not None:
                try:
                    os.close(self.master_fd)
                except OSError:
                    pass
                self.master_fd = None
            if not self.use_pty and self.proc is not None:
                for stream in (self.proc.stdin, self.proc.stdout):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            with self._lock:
                self.return_code = return_code if return_code is not None else -1
                reason = self.stop_reason
                if reason == "timeout":
                    self.status = "timeout"
                    self.error = f"登录超时（{self.timeout_seconds:g} 秒）"
                elif reason in ("cancelled", "shutdown"):
                    self.status = "cancelled"
                    self.error = "登录已取消"
                elif self.return_code == 0:
                    self.status = "succeeded"
                    self.error = ""
                else:
                    self.status = "failed"
                    self.error = f"登录进程退出（退出码 {self.return_code}）"
                self.finished_at = time.monotonic()


class AuthSessionRegistry:
    def __init__(self, config: RunnerConfig):
        self._config = config
        self._lock = threading.Lock()
        self._sessions: dict[str, AuthSession] = {}
        self._closing = False

    def _prune_locked(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, item in self._sessions.items() if item.is_expired(now)]
        for sid in expired:
            del self._sessions[sid]

    def create(
        self,
        *,
        session_id: str,
        argv: list,
        executable: str,
        home: str,
        env: dict,
        timeout_seconds: float,
        use_pty: bool,
        run_as,
    ) -> tuple[AuthSession, int]:
        home_real = os.path.realpath(home)
        with self._lock:
            self._prune_locked()
            if self._closing:
                raise RequestError(503, "Runner 正在关闭")
            if session_id in self._sessions:
                raise RequestError(409, f"登录会话 {session_id} 已存在")
            active_sessions = [item for item in self._sessions.values() if item.status == "running"]
            if len(active_sessions) >= AUTH_SESSION_MAX_CONCURRENCY:
                raise RequestError(429, f"登录会话并发已满（最多 {AUTH_SESSION_MAX_CONCURRENCY} 个）")
            for existing in active_sessions:
                if os.path.realpath(existing.home) == home_real:
                    raise RequestError(409, "该 Agent 已有进行中的登录会话，请先完成或取消后再试")
            session = AuthSession(
                session_id=session_id,
                argv=argv,
                executable=executable,
                home=home,
                env=env,
                timeout_seconds=timeout_seconds,
                use_pty=use_pty,
                run_as=run_as,
                config=self._config,
            )
            self._sessions[session_id] = session
        try:
            pid = session.start()
        except Exception as exc:
            with self._lock:
                if self._sessions.get(session_id) is session:
                    del self._sessions[session_id]
            message = getattr(exc, "strerror", None) or str(exc)
            raise RequestError(500, f"启动登录进程失败：{message}") from None
        return session, pid

    def get(self, session_id: str) -> AuthSession:
        with self._lock:
            self._prune_locked()
            session = self._sessions.get(session_id)
        if session is None:
            raise RequestError(404, "登录会话不存在或已过期")
        return session

    def cancel(self, session_id: str) -> bool:
        with self._lock:
            self._prune_locked()
            session = self._sessions.get(session_id)
        if session is None:
            return False
        return session.terminate("cancelled")

    def close_and_stop_all(self) -> None:
        with self._lock:
            self._closing = True
            sessions = list(self._sessions.values())
        for session in sessions:
            session.terminate("shutdown")


# --------------------------------------------------------------------------- HTTP


class _ChunkedWriter:
    """HTTP/1.1 chunked 编码，每个事件一个 chunk，写失败即视为客户端断开。"""

    def __init__(self, wfile):
        self._wfile = wfile
        self.broken = False

    def send(self, event: dict) -> bool:
        data = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        return self._write(b"%x\r\n" % len(data) + data + b"\r\n")

    def finish(self) -> None:
        self._write(b"0\r\n\r\n")

    def _write(self, frame: bytes) -> bool:
        if self.broken:
            return False
        try:
            self._wfile.write(frame)
            self._wfile.flush()
            return True
        except (OSError, ValueError):
            self.broken = True
            return False


class _LimitedText:
    def __init__(self, limit: int):
        self._limit = limit
        self._size = 0
        self._lines: list = []

    def add(self, text: str) -> bool:
        if self._size < self._limit:
            piece = text[: self._limit - self._size]
            self._lines.append(piece)
            self._size += len(piece) + 1
        return True

    def text(self) -> str:
        return "\n".join(self._lines)


def _watch_disconnect(sock, done: threading.Event, events: queue.Queue) -> None:
    """客户端关闭连接时向事件队列投递 disconnected（即使 CLI 长时间没有输出）。"""
    while not done.is_set():
        try:
            readable, _, _ = select.select([sock], [], [], 0.5)
            if not readable:
                continue
            data = sock.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            events.put(("disconnected", None))
            return
        if not data:
            events.put(("disconnected", None))
            return
        done.wait(0.5)


def _check_result(ok: bool, return_code, stdout: str, stderr: str, error: str) -> dict:
    return {"ok": ok, "return_code": return_code, "stdout": stdout, "stderr": stderr, "error": error}


class RunnerRequestHandler(BaseHTTPRequestHandler):
    server_version = f"TaskNexusAIRunner/{VERSION}"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT_SECONDS

    def log_message(self, format, *args):  # noqa: A002 - 覆盖基类签名
        LOGGER.debug("%s %s", self.address_string(), format % args)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    # ------------------------------------------------------------------ 分发

    def _handle(self, method: str) -> None:
        self.close_connection = True
        self._response_started = False
        path = urlsplit(self.path).path
        try:
            if not self._authorized():
                self._send_json(401, {"error": "未授权：缺少或错误的 Bearer Token"}, {"WWW-Authenticate": "Bearer"})
                return
            if path == "/health":
                self._require_method(method, "GET")
                self._handle_health()
            elif path == "/run":
                self._require_method(method, "POST")
                self._handle_run()
            elif path == "/check":
                self._require_method(method, "POST")
                self._handle_check()
            elif path == "/auth/sessions":
                self._require_method(method, "POST")
                self._handle_auth_session_create()
            else:
                cancel_match = CANCEL_PATH_PATTERN.fullmatch(path)
                if cancel_match:
                    self._require_method(method, "POST")
                    self._handle_cancel(unquote(cancel_match.group(1)))
                    return
                auth_input_match = AUTH_SESSION_INPUT_PATH_PATTERN.fullmatch(path)
                if auth_input_match:
                    self._require_method(method, "POST")
                    self._handle_auth_session_input(unquote(auth_input_match.group(1)))
                    return
                auth_cancel_match = AUTH_SESSION_CANCEL_PATH_PATTERN.fullmatch(path)
                if auth_cancel_match:
                    self._require_method(method, "POST")
                    self._handle_auth_session_cancel(unquote(auth_cancel_match.group(1)))
                    return
                auth_get_match = AUTH_SESSION_PATH_PATTERN.fullmatch(path)
                if auth_get_match:
                    self._require_method(method, "GET")
                    self._handle_auth_session_poll(unquote(auth_get_match.group(1)))
                    return
                raise RequestError(404, "接口不存在")
        except RequestError as exc:
            if self._response_started:
                LOGGER.warning("响应已开始，无法返回错误：%s", exc.message)
            else:
                self._send_json(exc.status, {"error": exc.message})
        except Exception:
            LOGGER.exception("处理请求出错：%s %s", method, path)
            if not self._response_started:
                self._send_json(500, {"error": "Runner 内部错误"})

    @staticmethod
    def _require_method(method: str, expected: str) -> None:
        if method != expected:
            raise RequestError(405, "请求方法不允许")

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization") or ""
        scheme, _, credentials = header.partition(" ")
        if scheme.lower() != "bearer" or not credentials.strip():
            return False
        expected = self.server.config.token.encode("utf-8")
        return hmac.compare_digest(credentials.strip().encode("utf-8", "replace"), expected)

    def _read_json(self) -> dict:
        if self.headers.get("Transfer-Encoding"):
            raise RequestError(411, "请求体必须带 Content-Length")
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise RequestError(411, "请求体必须带 Content-Length")
        try:
            length = int(length_header)
        except ValueError:
            raise RequestError(400, "Content-Length 不合法") from None
        if length < 0:
            raise RequestError(400, "Content-Length 不合法")
        if length > MAX_REQUEST_BYTES:
            raise RequestError(413, "请求体过大")
        raw = self.rfile.read(length) if length else b""
        if len(raw) != length:
            raise RequestError(400, "请求体不完整")
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            raise RequestError(400, "请求体不是合法的 JSON") from None
        if not isinstance(data, dict):
            raise RequestError(400, "请求体必须是 JSON 对象")
        return data

    def _send_json(self, status: int, payload: dict, extra_headers=None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self._response_started = True
        try:
            self.wfile.write(body)
        except OSError:
            pass

    # ------------------------------------------------------------------ 接口

    def _handle_health(self) -> None:
        self._send_json(
            200,
            {
                "status": "ok",
                "version": VERSION,
                "active_runs": self.server.registry.active_count(),
                "max_concurrency": self.server.config.max_concurrency,
            },
        )

    def _handle_cancel(self, run_id: str) -> None:
        cancelled = self.server.registry.cancel(run_id)
        LOGGER.info("run_id=%s 取消请求 cancelled=%s", _short(run_id, 128), cancelled)
        self._send_json(200, {"cancelled": cancelled})

    def _handle_run(self) -> None:
        server = self.server
        config = server.config
        body = self._read_json()
        run_id = validate_run_id(body.get("run_id"))
        argv = validate_argv(body.get("argv"))
        executable = resolve_executable(argv[0], config)
        stdin_text = validate_stdin(body.get("stdin"))
        cwd_root, cwd_parts = resolve_allowed_dir(body.get("cwd"), config.allowed_workdirs, "cwd", allow_root=True)
        home_root, home_parts = resolve_allowed_dir(body.get("home"), config.allowed_homes, "home", allow_root=False)
        env = validate_env(body.get("env"))
        temp_files = validate_temp_files(body.get("temp_files"))
        timeout = validate_timeout(body.get("timeout_seconds"), config.max_timeout_seconds, config.max_timeout_seconds)

        record = server.registry.reserve(run_id)
        label = f"run_id={run_id}"
        temp_dir = None
        try:
            home = prepare_directory(home_root, home_parts, server.run_as, private=True, label="home")
            cwd = prepare_directory(cwd_root, cwd_parts, server.run_as, private=False, label="cwd")
            temp_dir = prepare_temp_files(cwd, run_id, temp_files, server.run_as)
            process = ManagedProcess(
                argv=argv,
                executable=executable,
                cwd=cwd,
                env=build_child_env(config, home, cwd, env),
                stdin_text=stdin_text,
                run_as=server.run_as,
                kill_grace_seconds=config.kill_grace_seconds,
                max_line_bytes=config.max_line_bytes,
                label=label,
                landlock_policy=build_landlock_policy(config, home, cwd, executable),
            )
            try:
                process.start()
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                LOGGER.error("%s 启动失败 argv0=%s error=%s", label, argv[0], exc.__class__.__name__)
                message = getattr(exc, "strerror", None) or str(exc)
                raise RequestError(500, f"启动进程失败：{message}") from None
            started_at = time.monotonic()
            LOGGER.info("%s 已启动 argv0=%s pid=%s timeout=%gs", label, argv[0], process.proc.pid, timeout)
            record.attach(process)
            return_code, reason, disconnected = self._stream(process, started_at + timeout, label)
            LOGGER.info(
                "%s 已结束 argv0=%s return_code=%s stop_reason=%s client_disconnected=%s duration=%.1fs",
                label,
                argv[0],
                return_code,
                reason,
                disconnected,
                time.monotonic() - started_at,
            )
        finally:
            cleanup_temp_files(temp_dir)
            server.registry.release(record)

    def _stream(self, process: ManagedProcess, deadline: float, label: str):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self._response_started = True
        writer = _ChunkedWriter(self.wfile)
        if not writer.send({"type": "started", "pid": process.proc.pid}):
            process.terminate("disconnected")
        done = threading.Event()
        threading.Thread(
            target=_watch_disconnect, args=(self.connection, done, process.events), daemon=True, name=f"watch-{label}"
        ).start()
        try:
            return_code = process.drive(deadline, lambda kind, text: writer.send({"type": kind, "line": text}))
        except Exception:
            LOGGER.exception("%s 转发输出出错", label)
            writer.send({"type": "error", "message": "Runner 转发进程输出时出错"})
            process.terminate("error")
            return_code = process.wait_exit(process.kill_grace_seconds + 2)
        finally:
            done.set()
        reason = process.stop_reason
        writer.send(
            {
                "type": "exit",
                "return_code": return_code if return_code is not None else -1,
                "timed_out": reason == "timeout",
                "cancelled": reason == "cancelled",
                "stderr_tail": process.stderr_tail(),
            }
        )
        writer.finish()
        return return_code, reason, writer.broken

    def _handle_check(self) -> None:
        server = self.server
        config = server.config
        body = self._read_json()
        argv = validate_argv(body.get("argv"))
        home_root, home_parts = resolve_allowed_dir(body.get("home"), config.allowed_homes, "home", allow_root=False)
        env = validate_env(body.get("env"))
        timeout = validate_timeout(
            body.get("timeout_seconds"),
            CHECK_DEFAULT_TIMEOUT_SECONDS,
            min(CHECK_MAX_TIMEOUT_SECONDS, config.max_timeout_seconds),
        )
        try:
            executable = resolve_executable(argv[0], config)
        except ExecutableNotFound as exc:
            self._send_json(200, _check_result(False, None, "", "", exc.message))
            return
        if not server.check_slots.acquire(blocking=False):
            raise RequestError(429, "Runner 检测并发已满")
        try:
            home = prepare_directory(home_root, home_parts, server.run_as, private=True, label="home")
            process = ManagedProcess(
                argv=argv,
                executable=executable,
                cwd=home,
                env=build_child_env(config, home, home, env),
                stdin_text=None,
                run_as=server.run_as,
                kill_grace_seconds=config.kill_grace_seconds,
                max_line_bytes=config.max_line_bytes,
                label=f"check argv0={argv[0]}",
                landlock_policy=build_landlock_policy(config, home, home, executable),
            )
            try:
                process.start()
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                message = getattr(exc, "strerror", None) or str(exc)
                self._send_json(200, _check_result(False, None, "", "", f"启动进程失败：{message}"))
                return
            stdout = _LimitedText(CHECK_OUTPUT_LIMIT)
            stderr = _LimitedText(CHECK_OUTPUT_LIMIT)
            return_code = process.drive(
                time.monotonic() + timeout,
                lambda kind, text: (stdout if kind == "stdout" else stderr).add(text),
            )
        finally:
            server.check_slots.release()
        timed_out = process.stop_reason == "timeout"
        ok = return_code == 0 and not timed_out
        if ok:
            error = ""
        elif timed_out:
            error = f"检测超时（{timeout:g} 秒）"
        else:
            error = f"进程退出码 {return_code}"
        LOGGER.info("check argv0=%s return_code=%s timed_out=%s", argv[0], return_code, timed_out)
        self._send_json(200, _check_result(ok, return_code, stdout.text(), stderr.text(), error))

    def _handle_auth_session_create(self) -> None:
        server = self.server
        config = server.config
        body = self._read_json()
        session_id = validate_run_id(body.get("session_id"))
        argv = validate_argv(body.get("argv"))
        executable = resolve_executable(argv[0], config)
        home_root, home_parts = resolve_allowed_dir(body.get("home"), config.allowed_homes, "home", allow_root=False)
        env = validate_auth_env(body.get("env"))
        timeout = validate_timeout(
            body.get("timeout_seconds"),
            AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS,
            AUTH_SESSION_MAX_TIMEOUT_SECONDS,
        )
        use_pty = bool(body.get("use_pty", True))
        home = prepare_directory(home_root, home_parts, server.run_as, private=True, label="home")
        session, pid = server.auth_registry.create(
            session_id=session_id,
            argv=argv,
            executable=executable,
            home=home,
            env=build_auth_child_env(config, home, env),
            timeout_seconds=timeout,
            use_pty=use_pty,
            run_as=server.run_as,
        )
        LOGGER.info("auth session_id=%s 已启动 argv0=%s pid=%s use_pty=%s", session_id, argv[0], pid, use_pty)
        self._send_json(200, {"session_id": session.session_id, "status": session.status, "pid": pid})

    def _handle_auth_session_poll(self, session_id: str) -> None:
        query = parse_qs(urlsplit(self.path).query)
        raw_offset = (query.get("offset") or ["0"])[0]
        try:
            offset = max(0, int(raw_offset))
        except ValueError:
            raise RequestError(400, "offset 必须是非负整数") from None
        session = self.server.auth_registry.get(session_id)
        self._send_json(200, session.snapshot(offset))

    def _handle_auth_session_input(self, session_id: str) -> None:
        body = self._read_json()
        data = body.get("data")
        if not _is_clean_text(data):
            raise RequestError(400, "data 必须是合法字符串（不能含 NUL）")
        session = self.server.auth_registry.get(session_id)
        session.write_input(data)
        self._send_json(200, {"ok": True})

    def _handle_auth_session_cancel(self, session_id: str) -> None:
        cancelled = self.server.auth_registry.cancel(session_id)
        LOGGER.info("auth session_id=%s 取消请求 cancelled=%s", _short(session_id, 128), cancelled)
        self._send_json(200, {"cancelled": cancelled})


class RunnerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, config: RunnerConfig, *, switch_user=None):
        config.validate()
        if os.name != "posix":
            raise OSError("Runner 仅支持 POSIX 系统")
        self.config = config
        if switch_user is None:
            switch_user = os.geteuid() == 0
        self.run_as = (config.run_as_uid, config.run_as_gid) if switch_user else None
        self.registry = RunRegistry(config)
        self.auth_registry = AuthSessionRegistry(config)
        self.check_slots = threading.BoundedSemaphore(config.max_concurrency)
        for root in tuple(config.allowed_workdirs) + tuple(config.allowed_homes):
            os.makedirs(os.path.realpath(root), mode=0o755, exist_ok=True)
        self.address_family = socket.AF_INET6 if ":" in config.host else socket.AF_INET
        super().__init__((config.host, config.port), RunnerRequestHandler)

    def shutdown_gracefully(self) -> None:
        LOGGER.info("收到退出信号，终止所有运行")
        self.registry.close_and_stop_all()
        self.auth_registry.close_and_stop_all()
        deadline = time.monotonic() + self.config.kill_grace_seconds + 2
        while self.registry.active_count() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.shutdown()


def create_server(config: RunnerConfig, *, switch_user=None) -> RunnerServer:
    return RunnerServer(config, switch_user=switch_user)


# --------------------------------------------------------------------------- 入口


def healthcheck() -> int:
    token = (os.environ.get("RUNNER_TOKEN") or "").strip()
    if not token:
        print("RUNNER_TOKEN 未设置", file=sys.stderr)
        return 1
    try:
        host, port = parse_bind(os.environ.get("RUNNER_BIND") or DEFAULT_BIND)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if host in ("", "0.0.0.0"):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    url_host = f"[{host}]" if ":" in host else host
    request = urllib.request.Request(f"http://{url_host}:{port}/health", headers={"Authorization": f"Bearer {token}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"健康检查失败：{exc}", file=sys.stderr)
        return 1
    return 0 if data.get("status") == "ok" else 1


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    logging.basicConfig(
        level=(os.environ.get("RUNNER_LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if "--healthcheck" in args:
        return healthcheck()
    try:
        config = load_config(os.environ)
        server = create_server(config)
    except (ValueError, OSError) as exc:
        LOGGER.error("Runner 启动失败：%s", exc)
        return 2
    if server.run_as is None:
        LOGGER.warning(
            "Runner 未以 root 运行（euid=%s），CLI 将以当前用户运行，不会切换到 uid=%s gid=%s",
            os.geteuid(),
            config.run_as_uid,
            config.run_as_gid,
        )
    if len(config.token) < 16:
        LOGGER.warning("RUNNER_TOKEN 过短，建议至少 32 个随机字符")
    LOGGER.info(
        "Runner %s 监听 %s:%s executables=%s workdirs=%s homes=%s max_concurrency=%s max_timeout=%ss path_isolation=%s",
        VERSION,
        config.host,
        server.server_address[1],
        ",".join(config.allowed_executables),
        ",".join(config.allowed_workdirs),
        ",".join(config.allowed_homes),
        config.max_concurrency,
        config.max_timeout_seconds,
        config.enable_path_isolation,
    )

    def _on_signal(signum, frame):
        threading.Thread(target=server.shutdown_gracefully, daemon=True, name="shutdown").start()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
