"""CLI 执行通道（RUNTIME_CONTRACT.md 第 2 节）。

只依赖标准库和 requests，不导入 Django 或宿主模块。
"""

from __future__ import annotations

from .base import Transport, TransportBusy, TransportError
from .client_agent import CLIENT_AGENT_TARGET_PREFIX, ClientAgentTransport, parse_client_agent_target
from .local import LocalTransport
from .remote_http import RemoteHttpTransport

MODE_REMOTE_RUNNER = "remote_runner"
MODE_LOCAL = "local"

__all__ = [
    "CLIENT_AGENT_TARGET_PREFIX",
    "MODE_LOCAL",
    "MODE_REMOTE_RUNNER",
    "ClientAgentTransport",
    "LocalTransport",
    "RemoteHttpTransport",
    "Transport",
    "TransportBusy",
    "TransportError",
    "get_transport",
    "parse_client_agent_target",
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


def get_transport(
    execution_config: dict | None,
    target: str = "runner",
    *,
    context: dict | None = None,
) -> Transport:
    parsed_client_agent = parse_client_agent_target(target)
    if parsed_client_agent is not None:
        agent_id, workspace_name = parsed_client_agent
        meta = context if isinstance(context, dict) else {}
        return ClientAgentTransport(
            agent_id,
            workspace_name,
            workspace_id=meta.get("workspace_id"),
            pipeline_id=str(meta.get("pipeline_id") or ""),
            session_id=str(meta.get("session_id") or ""),
            provider_key=str(meta.get("provider_key") or ""),
        )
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
