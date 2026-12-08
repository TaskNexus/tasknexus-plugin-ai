"""Agent 注册与运行服务：Web、外部 PAT 接口和跨插件服务（ai.agents / ai.runtime）共用。"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Iterator

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from config.permissions import check_platform_permission, check_project_permission
from plugin_system.crypto import encrypt_secret
from plugin_system.sdk.services import get_service
from projects.models import Project
from users.models import PersonalAccessToken

from ..config_schema import (
    AgentConfigError,
    ResolvedAgent,
    get_execution_config,
    get_project_default_agent_id,
    list_global_agents_public,
    list_project_agents,
    resolve_global_agent,
    resolve_project_agent,
    validate_mcp_servers,
)
from ..events import fetch_events_after, publish_run_update
from ..models import AgentRun, ChatMessage, ChatSession
from ..providers import list_provider_metadata
from ..runners import TransportError, get_transport

logger = logging.getLogger("django")

MAX_PROMPT_CHARS = 200_000
SOURCES = ("web", "api", "service", "pipeline", "autotest", "client_agent")
AUTOMATION_SOURCES = frozenset({"pipeline", "autotest", "client_agent"})
INTERNAL_MCP_SOURCES = frozenset({"service", "pipeline", "autotest", "client_agent"})


class AgentRunError(Exception):
    def __init__(self, message: str, *, code: str = "invalid", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status

    def to_dict(self) -> dict[str, str]:
        return {"error": self.message, "code": self.code}


def _get_project(project_id: Any) -> Project:
    try:
        return Project.objects.get(id=int(project_id))
    except (TypeError, ValueError):
        raise AgentRunError("缺少或无效的 project_id。")
    except Project.DoesNotExist:
        raise AgentRunError("项目不存在。", code="not_found", status=404)


def _check_permission(user, project: Project, action: str) -> None:
    try:
        check_project_permission(user, project, action)
    except PermissionDenied as exc:
        raise AgentRunError(f"没有 {action} 权限：{exc.detail}", code="forbidden", status=403)


def can_chat(user, project: Project) -> bool:
    try:
        check_project_permission(user, project, "agent.chat")
        return True
    except PermissionDenied:
        return False


def _title_from_prompt(prompt: str) -> str:
    title = " ".join(prompt.split())
    return (title[:40] + "…") if len(title) > 40 else (title or "New Chat")


def _cancel_on_runner(run_id: int) -> None:
    try:
        get_transport(get_execution_config(include_secrets=True)).cancel(str(run_id))
    except TransportError:
        logger.warning("AI run %s cancel on runner failed", run_id, exc_info=True)
    except Exception:
        logger.exception("AI run %s cancel on runner failed", run_id)


def cleanup_run_resources(caller_meta: dict[str, Any] | None) -> None:
    if not isinstance(caller_meta, dict) or not caller_meta:
        return
    lease_id = str(caller_meta.get("autotest_lease_id") or "").strip()
    if lease_id:
        try:
            service = get_service("autotest.device_mcp")
            if service is not None:
                service.revoke_lease(lease_id)
        except Exception:
            logger.warning("AI run autotest lease cleanup failed: %s", lease_id, exc_info=True)
    platform_token_id = caller_meta.get("platform_token_id")
    if platform_token_id:
        try:
            PersonalAccessToken.objects.filter(
                id=int(platform_token_id),
                name__startswith="tn-platform-mcp:task:",
            ).delete()
        except Exception:
            logger.warning("AI run platform token cleanup failed: %s", platform_token_id, exc_info=True)


def finish_run(run_id: int, *, status: str, error: str = "", exit_code: int | None = None, only_active: bool = True) -> bool:
    queryset = AgentRun.objects.filter(id=run_id)
    if only_active:
        queryset = queryset.filter(status__in=AgentRun.ACTIVE_STATUSES)
    caller_meta = AgentRun.objects.filter(id=run_id).values_list("caller_meta", flat=True).first()
    updated = queryset.update(
        status=status,
        error=error,
        exit_code=exit_code,
        runtime_secrets_encrypted="",
        finished_at=timezone.now(),
    )
    if updated:
        cleanup_run_resources(caller_meta)
        run = AgentRun.objects.filter(id=run_id).values_list("last_seq", flat=True).first() or 0
        publish_run_update(run_id, run)
    return bool(updated)


class AgentRegistryService:
    def list_providers(self) -> list[dict[str, Any]]:
        return list_provider_metadata()

    def list_agents(self, user, project_id: Any) -> list[dict[str, Any]]:
        if project_id in (None, ""):
            # 项目设置页用来列出可绑定的全局 Agent；只含公开字段，不含命令、环境变量和密钥
            return [agent.to_public_dict() for agent in list_global_agents_public()]
        project = _get_project(project_id)
        if not can_chat(user, project):
            raise AgentRunError("没有 agent.chat 权限。", code="forbidden", status=403)
        return [agent.to_public_dict() for agent in list_project_agents(project.id)]

    def default_agent_id(self, project_id: int) -> str:
        return get_project_default_agent_id(project_id)

    def check_agent(self, user, agent_id: str, project_id: Any = None) -> dict[str, Any]:
        try:
            if project_id in (None, ""):
                try:
                    check_platform_permission(user, "platform.plugin_manage")
                except PermissionDenied:
                    raise AgentRunError("检测全局 Agent 需要插件管理权限。", code="forbidden", status=403)
                agent = resolve_global_agent(agent_id)
            else:
                project = _get_project(project_id)
                _check_permission(user, project, "agent.run")
                agent = resolve_project_agent(project.id, agent_id)
        except AgentConfigError as exc:
            raise AgentRunError(str(exc), code="not_found", status=404)
        if agent.provider is None:
            return {"ok": False, "version": "", "error": agent.unavailable_reason}
        try:
            argv = list(agent.provider.build_version_command(agent.executable))
            result = get_transport(get_execution_config(include_secrets=True)).check(
                argv=argv,
                home=agent.home_dir,
                env=agent.env,
                timeout_seconds=20,
            )
        except TransportError as exc:
            return {"ok": False, "version": "", "error": f"Runner 不可用：{exc}"}
        except Exception as exc:
            logger.exception("AI agent check failed: %s", agent_id)
            return {"ok": False, "version": "", "error": str(exc)}
        stdout = str(result.get("stdout") or "").strip()
        return {
            "ok": bool(result.get("ok")),
            "version": stdout.splitlines()[0] if stdout else "",
            "error": str(result.get("error") or result.get("stderr") or "").strip()[-2000:] if not result.get("ok") else "",
        }


class AgentRuntimeService:
    """跨插件服务 ai.runtime：其它插件可以发起、等待、取消 Agent 运行。"""

    # ------------------------------------------------------------------ start
    def start_run(
        self,
        *,
        user,
        project_id: Any,
        prompt: str,
        agent_id: str = "",
        session_id: Any = None,
        external_session_key: str = "",
        native_session_id: str = "",
        model: str = "",
        source: str = "web",
        mcp_servers: list[dict[str, Any]] | None = None,
        caller_meta: dict[str, Any] | None = None,
        timeout_seconds: int | None = None,
        bypass_user_limit: bool = False,
    ) -> tuple[AgentRun, ChatSession]:
        if source not in SOURCES:
            raise AgentRunError("无效的 source。")
        prompt = str(prompt or "")
        if not prompt.strip():
            raise AgentRunError("prompt 不能为空。")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise AgentRunError(f"prompt 不能超过 {MAX_PROMPT_CHARS} 个字符。")
        modes = [bool(session_id), bool(str(external_session_key or "").strip()), bool(str(native_session_id or "").strip())]
        if sum(modes) > 1:
            raise AgentRunError("session_id、external_session_key、native_session_id 只能三选一。")
        try:
            normalized_mcp_servers = validate_mcp_servers(mcp_servers)
        except AgentConfigError as exc:
            raise AgentRunError(str(exc))
        if normalized_mcp_servers and source not in INTERNAL_MCP_SOURCES:
            try:
                check_platform_permission(user, "platform.plugin_manage")
            except PermissionDenied:
                raise AgentRunError("动态挂载 MCP 需要内部服务调用或平台插件管理权限。", code="forbidden", status=403)
        project = _get_project(project_id)
        _check_permission(user, project, "agent.run")

        execution = get_execution_config()
        clean_caller_meta = dict(caller_meta) if isinstance(caller_meta, dict) else {}
        if timeout_seconds not in (None, ""):
            try:
                parsed_timeout = int(timeout_seconds)
            except (TypeError, ValueError):
                raise AgentRunError("timeout_seconds 必须是正整数。")
            if parsed_timeout <= 0:
                raise AgentRunError("timeout_seconds 必须是正整数。")
            clean_caller_meta["timeout_seconds"] = min(parsed_timeout, execution["max_timeout_seconds"])

        with transaction.atomic():
            session = self._resolve_session(
                user=user,
                project=project,
                agent_id=str(agent_id or "").strip(),
                session_id=session_id,
                external_session_key=str(external_session_key or "").strip(),
                native_session_id=str(native_session_id or "").strip(),
                source=source,
            )
            try:
                agent = resolve_project_agent(project.id, session.agent_id, include_secrets=False)
            except AgentConfigError as exc:
                raise AgentRunError(str(exc), code="provider_unavailable", status=503)
            if not agent.available:
                raise AgentRunError(agent.unavailable_reason, code="provider_unavailable", status=503)
            if normalized_mcp_servers and not agent.metadata.get("supports_dynamic_mcp"):
                raise AgentRunError(f"Agent {agent.name}（{agent.provider_key}）不支持按次动态挂载 MCP 服务。")
            try:
                resolved_model = agent.resolve_model(model or session.model or "")
            except AgentConfigError as exc:
                raise AgentRunError(str(exc))

            if AgentRun.objects.filter(session=session, status__in=AgentRun.ACTIVE_STATUSES).exists():
                raise AgentRunError("该会话已有进行中的运行，请等待结束或先停止。", code="session_busy", status=409)
            active = AgentRun.objects.filter(status__in=AgentRun.ACTIVE_STATUSES)
            if active.count() >= execution["max_concurrency"]:
                raise AgentRunError("AI Agent 并发已满，请稍后再试。", code="concurrency_limit", status=429)
            use_automation_quota = source in AUTOMATION_SOURCES or (
                bypass_user_limit and source in INTERNAL_MCP_SOURCES
            )
            if use_automation_quota:
                project_auto_active = active.filter(project_id=project.id, source__in=AUTOMATION_SOURCES).count()
                if project_auto_active >= execution["max_automation_concurrency"]:
                    raise AgentRunError(
                        f"该项目自动化 AI 并发已满（最多 {execution['max_automation_concurrency']} 个），请稍后再试。",
                        code="concurrency_limit",
                        status=429,
                    )
            elif active.filter(user=user).count() >= execution["max_runs_per_user"]:
                raise AgentRunError(
                    f"每人最多同时运行 {execution['max_runs_per_user']} 个 Agent，请等待已有运行结束。",
                    code="concurrency_limit",
                    status=429,
                )

            self._lock_session_environment(session, agent, resolved_model)
            user_message = ChatMessage.objects.create(session=session, role="user", content=prompt)
            runtime_secrets_encrypted = (
                encrypt_secret(json.dumps({"mcp_servers": normalized_mcp_servers}, ensure_ascii=False))
                if normalized_mcp_servers
                else ""
            )
            run = AgentRun.objects.create(
                session=session,
                user=user,
                project_id=project.id,
                agent_id=agent.id,
                provider=agent.provider_key,
                model=resolved_model,
                source=source,
                user_message=user_message,
                caller_meta=clean_caller_meta,
                runtime_secrets_encrypted=runtime_secrets_encrypted,
            )
            if session.title in ("", "New Chat"):
                session.title = _title_from_prompt(prompt)
            session.save()

            run_id = run.id
            transaction.on_commit(lambda: self._enqueue(run_id))
        return run, session

    @staticmethod
    def _enqueue(run_id: int) -> None:
        from ..tasks import execute_agent_run

        try:
            execute_agent_run.apply_async(args=[run_id])
        except Exception as exc:
            logger.exception("AI run %s enqueue failed", run_id)
            finish_run(run_id, status=AgentRun.STATUS_FAILED, error=f"任务入队失败：{exc}")

    def _resolve_session(
        self,
        *,
        user,
        project: Project,
        agent_id: str,
        session_id: Any,
        external_session_key: str,
        native_session_id: str,
        source: str,
    ) -> ChatSession:
        base = ChatSession.objects.select_for_update().filter(user=user, project_id=project.id)
        if session_id:
            try:
                session = base.get(id=int(session_id))
            except (TypeError, ValueError, ChatSession.DoesNotExist):
                raise AgentRunError("会话不存在。", code="not_found", status=404)
            if session.is_legacy:
                raise AgentRunError("这是旧版会话，只能查看，请新建会话。")
            if agent_id and agent_id != session.agent_id:
                raise AgentRunError("会话已绑定其它 Agent，不能切换。")
            return session

        agent_id = agent_id or get_project_default_agent_id(project.id)
        if not agent_id:
            raise AgentRunError("该项目没有可用的 Agent。", code="provider_unavailable", status=503)

        if native_session_id:
            session = base.filter(agent_id=agent_id, native_session_id=native_session_id).order_by("-id").first()
            if session is None:
                raise AgentRunError("找不到属于你的该原生会话。", code="not_found", status=404)
            return session

        if external_session_key:
            session = base.filter(agent_id=agent_id, external_session_key=external_session_key).first()
            if session is not None:
                return session
            try:
                with transaction.atomic():
                    return ChatSession.objects.create(
                        user=user,
                        project_id=project.id,
                        agent_id=agent_id,
                        external_session_key=external_session_key,
                        source=source,
                    )
            except IntegrityError:
                return base.get(agent_id=agent_id, external_session_key=external_session_key)

        return ChatSession.objects.create(user=user, project_id=project.id, agent_id=agent_id, source=source)

    @staticmethod
    def _lock_session_environment(session: ChatSession, agent: ResolvedAgent, model: str) -> None:
        """首轮锁定 provider / working_dir / home_dir，之后续聊沿用，避免原生会话找不到。"""
        if not session.provider:
            session.provider = agent.provider_key
        if not session.working_dir:
            session.working_dir = agent.working_dir
        if not session.home_dir:
            session.home_dir = agent.home_dir
        session.model = model

    # ------------------------------------------------------------------ read
    def get_run(self, *, user, run_id: Any) -> AgentRun:
        try:
            return AgentRun.objects.get(id=int(run_id), user=user)
        except (TypeError, ValueError, AgentRun.DoesNotExist):
            raise AgentRunError("运行不存在。", code="not_found", status=404)

    def iter_events(self, *, user, run_id: Any, after: int = 0, poll_seconds: float = 0.5) -> Iterator[dict[str, Any]]:
        """同步迭代事件直到运行结束；供其它插件在 worker 中使用。"""
        run = self.get_run(user=user, run_id=run_id)
        last = int(after or 0)
        while True:
            events = fetch_events_after(run.id, last)
            for event in events:
                last = event["seq"]
                yield event
            if events:
                continue
            run.refresh_from_db()
            if run.status in AgentRun.TERMINAL_STATUSES and run.last_seq <= last:
                return
            time.sleep(poll_seconds)

    def wait(self, *, user, run_id: Any, timeout_seconds: float, poll_seconds: float = 0.5) -> AgentRun:
        run = self.get_run(user=user, run_id=run_id)
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while run.status in AgentRun.ACTIVE_STATUSES and time.monotonic() < deadline:
            time.sleep(poll_seconds)
            run.refresh_from_db()
        return run

    def invoke(self, *, user, wait_seconds: float = 60, **kwargs) -> tuple[AgentRun, ChatSession]:
        run, session = self.start_run(user=user, **kwargs)
        return self.wait(user=user, run_id=run.id, timeout_seconds=wait_seconds), session

    # ------------------------------------------------------------------ cancel
    def cancel_run(self, *, user, run_id: Any) -> AgentRun:
        run = self.get_run(user=user, run_id=run_id)
        if run.status not in AgentRun.ACTIVE_STATUSES:
            return run
        AgentRun.objects.filter(id=run.id).update(cancel_requested=True)
        cancelled_queued = AgentRun.objects.filter(id=run.id, status=AgentRun.STATUS_QUEUED).update(
            status=AgentRun.STATUS_CANCELLED,
            error="已取消。",
            runtime_secrets_encrypted="",
            finished_at=timezone.now(),
        )
        if cancelled_queued:
            cleanup_run_resources(run.caller_meta)
            last_seq = AgentRun.objects.filter(id=run.id).values_list("last_seq", flat=True).first() or 0
            publish_run_update(run.id, last_seq)
        else:
            _cancel_on_runner(run.id)
        run.refresh_from_db()
        return run


registry_service = AgentRegistryService()
runtime_service = AgentRuntimeService()
