"""CLI 执行通道（RUNTIME_CONTRACT.md 第 2 节）。

只依赖标准库和 requests，不导入 Django 或宿主模块。
"""

from __future__ import annotations

from .base import Transport, TransportBusy, TransportError
from .local import LocalTransport
from .remote_http import RemoteHttpTransport

MODE_REMOTE_RUNNER = "remote_runner"
MODE_LOCAL = "local"

__all__ = [
    "MODE_LOCAL",
    "MODE_REMOTE_RUNNER",
    "LocalTransport",
    "RemoteHttpTransport",
    "Transport",
    "TransportBusy",
    "TransportError",
    "get_transport",
    "resolve_runner_config",
    "resolve_runner_url",
]


def resolve_runner_config(execution_config: dict | None, target: str = "runner") -> dict:
    config = execution_config or {}
    clean_target = str(target or "runner").strip() or "runner"
    if clean_target == "runner":
        runner_url = str(config.get("runner_url") or "").strip()
        if not runner_url:
            raise TransportError("未配置 Runner 地址（execution.runner_url）")
        return {"key": "", "label": "默认直连", "url": runner_url, "vpn": False}
    if not clean_target.startswith("runner:"):
        raise TransportError(f"不支持的执行目标：{clean_target}")
    runner_key = clean_target[len("runner:"):].strip()
    runners = config.get("runners")
    entry = runners.get(runner_key) if isinstance(runners, dict) else None
    if not isinstance(entry, dict) or not str(entry.get("url") or "").strip():
        raise TransportError(f"未找到 Runner 配置：{runner_key}")
    return {
        "key": runner_key,
        "label": str(entry.get("label") or runner_key).strip(),
        "url": str(entry.get("url") or "").strip(),
        "vpn": bool(entry.get("vpn", False)),
    }


def resolve_runner_url(execution_config: dict | None, target: str = "runner") -> str:
    return resolve_runner_config(execution_config, target)["url"]


def get_transport(execution_config: dict | None, target: str = "runner") -> Transport:
    """按 execution 配置与目标 Runner 创建 Transport。runner_token 必须是已解密的明文。"""
    config = execution_config or {}
    mode = str(config.get("mode") or MODE_REMOTE_RUNNER).strip()
    if mode == MODE_REMOTE_RUNNER:
        runner_url = resolve_runner_url(config, target)
        runner_token = str(config.get("runner_token") or "").strip()
        if not runner_token:
            raise TransportError("未配置 Runner Token（execution.runner_token）")
        return RemoteHttpTransport(runner_url, runner_token)
    if mode == MODE_LOCAL:
        raw_concurrency = config.get("max_concurrency")
        if raw_concurrency not in (None, ""):
            return LocalTransport(max_concurrency=int(raw_concurrency))
        return LocalTransport()
    raise TransportError(f"不支持的执行模式：{mode}")
