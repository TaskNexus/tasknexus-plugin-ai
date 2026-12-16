from __future__ import annotations

from .base import Transport, TransportBusy, TransportError
from .client_agent import (
    CLIENT_AGENT_TARGET_PREFIX,
    ClientAgentTransport,
    parse_client_agent_target,
)

__all__ = [
    "CLIENT_AGENT_TARGET_PREFIX",
    "ClientAgentTransport",
    "Transport",
    "TransportBusy",
    "TransportError",
    "get_transport",
    "parse_client_agent_target",
]


def get_transport(
    execution_config: dict | None,
    target: str,
    *,
    context: dict | None = None,
) -> ClientAgentTransport:
    parsed = parse_client_agent_target(target)
    if parsed is None:
        raise TransportError(f"不支持的执行目标：{target}，必须为 client_agent:<agent_id>:<workspace_name>。")
    agent_id, workspace_name = parsed
    meta = context or {}
    return ClientAgentTransport(
        agent_id,
        workspace_name,
        workspace_id=meta.get("workspace_id"),
        pipeline_id=str(meta.get("pipeline_id") or ""),
        session_id=str(meta.get("session_id") or ""),
        provider_key=str(meta.get("provider_key") or ""),
        cwd_mode=str(meta.get("cwd_mode") or "workspace"),
        home_mode=str(meta.get("home_mode") or "session"),
    )
