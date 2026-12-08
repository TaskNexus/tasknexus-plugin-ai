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
    }
)
FORBIDDEN_ENV_PREFIXES = ("LD_", "DYLD_")
ENV_KEY_PATTERN = re.compile(r"[A-Z_][A-Z0-9_]*")

MAX_LINE_BYTES = 4 * 1024 * 1024
STDERR_TAIL_BYTES = 16 * 1024
KILL_GRACE_SECONDS = 5.0
DEFAULT_CHECK_TIMEOUT_SECONDS = 20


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

    def check(self, *, argv: list[str], home: str, env: dict[str, str], timeout_seconds: int = 20) -> dict:
        """-> {"ok": bool, "return_code": int | None, "stdout": str, "stderr": str, "error": str}"""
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
    ) -> Iterator[dict]:
        raise NotImplementedError

    def cancel(self, run_id: str) -> bool:
        raise NotImplementedError


def validate_env(env) -> dict[str, str]:
    """校验请求 env 的键名与取值，非法时抛 TransportError。"""
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise TransportError("env 必须是字典", status_code=400)
    result: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_PATTERN.fullmatch(key):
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


def check_result(ok: bool, return_code, stdout: str = "", stderr: str = "", error: str = "") -> dict:
    return {"ok": bool(ok), "return_code": return_code, "stdout": stdout, "stderr": stderr, "error": error}
