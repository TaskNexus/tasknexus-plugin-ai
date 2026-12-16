from __future__ import annotations

from typing import Any

from ..config_schema import get_project_execution_agent_ids
from ..models import AgentRun, AiMachineAccount, ChatSession
from .errors import AgentRunError
from .machine_accounts import AI_SANDBOX_WORKSPACE, get_modules_service, is_vpn_healthy


def _active_run_count(client_agent_id: int, provider_key: str) -> int:
    return AgentRun.objects.filter(
        status__in=AgentRun.ACTIVE_STATUSES,
        provider=provider_key,
        execution_target__startswith=f"client_agent:{int(client_agent_id)}:",
    ).count()


def require_account(client_agent_id: int, provider_key: str) -> AiMachineAccount:
    account = AiMachineAccount.objects.filter(
        client_agent_id=int(client_agent_id),
        provider_key=provider_key,
    ).first()
    if account is None:
        raise AgentRunError(
            f"构建机 #{client_agent_id} 未配置厂商 {provider_key} 的 AI 账号。",
            code="account_missing",
            status=400,
        )
    return account


def require_online_and_ready(client_agent_id: int, provider_key: str, *, pinned: bool = False) -> AiMachineAccount:
    modules = get_modules_service()
    info = modules.get_agent_info(int(client_agent_id))
    if info is None or info.get("status") != "ONLINE":
        message = "会话绑定的构建机离线。" if pinned else f"构建机 #{client_agent_id} 当前离线。"
        raise AgentRunError(message, code="agent_offline", status=503)
    module_id = f"ai.{provider_key}"
    if not modules.is_module_ready(int(client_agent_id), module_id):
        raise AgentRunError(
            f"构建机 {info['name']} 未安装或未就绪模块 {module_id}。",
            code="module_not_ready",
            status=503,
        )
    account = require_account(client_agent_id, provider_key)
    if account.egress == AiMachineAccount.EGRESS_VPN:
        healthy, reason = is_vpn_healthy(account.client_agent_id)
        if not healthy:
            raise AgentRunError(reason, code="vpn_unavailable", status=503)
    return account


def eligible_pool_agents(project_id: int, provider_key: str) -> list[AiMachineAccount]:
    pool_ids = get_project_execution_agent_ids(project_id)
    if not pool_ids:
        return []
    modules = get_modules_service()
    module_id = f"ai.{provider_key}"
    accounts = {
        account.client_agent_id: account
        for account in AiMachineAccount.objects.filter(
            client_agent_id__in=pool_ids,
            provider_key=provider_key,
        )
    }
    candidates: list[AiMachineAccount] = []
    for agent_id in pool_ids:
        account = accounts.get(agent_id)
        if account is None:
            continue
        info = modules.get_agent_info(agent_id)
        if info is None or info.get("status") != "ONLINE":
            continue
        if not modules.is_module_ready(agent_id, module_id):
            continue
        if account.egress == AiMachineAccount.EGRESS_VPN:
            healthy, _ = is_vpn_healthy(agent_id)
            if not healthy:
                continue
        candidates.append(account)
    return candidates


def least_loaded(candidates: list[AiMachineAccount], provider_key: str) -> AiMachineAccount | None:
    best_account: AiMachineAccount | None = None
    best_key: tuple[int, int] | None = None
    for account in candidates:
        active = _active_run_count(account.client_agent_id, provider_key)
        if active >= account.max_concurrency:
            continue
        rank = (active, account.client_agent_id)
        if best_key is None or rank < best_key:
            best_key = rank
            best_account = account
    return best_account


def select_execution_target(
    *,
    project_id: int,
    provider_key: str,
    session: ChatSession,
    workspace_target: dict[str, Any] | None,
) -> tuple[str, AiMachineAccount]:
    if workspace_target is not None:
        agent_id = int(workspace_target["agent_id"])
        workspace_name = str(workspace_target["workspace_name"]).strip()
        modules = get_modules_service()
        info = modules.get_agent_info(agent_id)
        if info is None or info.get("status") != "ONLINE":
            raise AgentRunError(f"工作区所在构建机 #{agent_id} 当前离线。", code="agent_offline", status=503)
        account = require_account(agent_id, provider_key)
        if account.egress == AiMachineAccount.EGRESS_VPN:
            healthy, reason = is_vpn_healthy(agent_id)
            if not healthy:
                raise AgentRunError(reason, code="vpn_unavailable", status=503)
        return f"client_agent:{agent_id}:{workspace_name}", account

    if session.client_agent_id:
        account = require_online_and_ready(session.client_agent_id, provider_key, pinned=True)
        if _active_run_count(account.client_agent_id, provider_key) >= account.max_concurrency:
            raise AgentRunError("会话绑定构建机的 AI 账号并发已满，请稍后再试。", code="concurrency_limit", status=429)
        return f"client_agent:{session.client_agent_id}:{AI_SANDBOX_WORKSPACE}", account

    candidates = eligible_pool_agents(project_id, provider_key)
    if not candidates:
        raise AgentRunError("项目 AI 执行 Agent 池中没有可用的构建机。", code="no_execution_agent", status=503)
    chosen = least_loaded(candidates, provider_key)
    if chosen is None:
        raise AgentRunError("AI 执行 Agent 池并发已满。", code="concurrency_limit", status=429)
    return f"client_agent:{chosen.client_agent_id}:{AI_SANDBOX_WORKSPACE}", chosen
