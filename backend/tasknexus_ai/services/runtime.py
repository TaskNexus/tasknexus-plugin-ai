"""Agent 注册与运行服务：Web、外部 PAT 接口和跨插件服务（ai.agents / ai.runtime）共用。"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Iterator

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from config.permissions import check_platform_permission, check_project_permission
from plugin_system.crypto import encrypt_secret
from plugin_system.sdk.services import get_service
from projects.models import Project

from ..config_schema import (
    AgentConfigError,
    ResolvedAgent,
    build_session_sandbox_dir,
    get_execution_config,
    get_project_default_agent_id,
    list_global_agents_public,
    list_project_agents,
    project_allows_workspace_dangerous_mode,
    resolve_global_agent,
    resolve_global_probe_context,
    resolve_project_agent,
    validate_mcp_servers,
    validate_model_name,
)
from ..events import fetch_events_after, publish_run_update
from ..models import AgentRun, ChatMessage, ChatSession
from ..providers import list_provider_metadata
from ..runners import (
    CLIENT_AGENT_TARGET_PREFIX,
    MODE_REMOTE_RUNNER,
    TransportError,
    get_transport,
    parse_client_agent_target,
    resolve_runner_config,
)
from .relay_specs import find_dangerous_workspace_mode_reason, resolve_relay_spec

logger = logging.getLogger("django")

MAX_PROMPT_CHARS = 200_000
SOURCE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
QUOTA_POOLS = ("user", "automation")
LEGACY_AUTOMATION_SOURCES = frozenset({"pipeline", "autotest", "client_agent"})
RUN_CLEANUP_SERVICE_PREFIX = "ai.run_cleanup."
CONTEXT_PROVIDER_SERVICE_PREFIX = "ai.context_provider."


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


def _execution_target_for_runner(runner: str) -> str:
    clean = str(runner or "").strip()
    return f"runner:{clean}" if clean else "runner"


def _cancel_on_runner(run_id: int) -> None:
    try:
        target = AgentRun.objects.filter(id=run_id).values_list("execution_target", flat=True).first() or "runner"
        get_transport(get_execution_config(include_secrets=True), target).cancel(str(run_id))
    except TransportError:
        logger.warning("AI run %s cancel on runner failed", run_id, exc_info=True)
    except Exception:
        logger.exception("AI run %s cancel on runner failed", run_id)


def cleanup_run_resources(caller_meta: dict[str, Any] | None, *, force: bool = False) -> None:
    if not isinstance(caller_meta, dict) or not caller_meta:
        return
    if not force and caller_meta.get("_defer_cleanup"):
        return
    handlers = caller_meta.get("_cleanup_handlers")
    if not isinstance(handlers, list):
        return
    for entry in handlers:
        if not isinstance(entry, dict):
            continue
        handler_key = str(entry.get("handler") or "").strip()
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        if not handler_key:
            continue
        try:
            service = get_service(f"{RUN_CLEANUP_SERVICE_PREFIX}{handler_key}")
            if service is None:
                continue
            cleanup_fn = getattr(service, "cleanup", None)
            if callable(cleanup_fn):
                cleanup_fn(payload)
            elif callable(service):
                service(payload)
        except Exception:
            logger.warning("AI run cleanup handler failed: %s", handler_key, exc_info=True)


def _normalize_cleanup_handlers(raw: Any) -> list[dict[str, Any]]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise AgentRunError("cleanup_handlers 必须是列表。")
    result: list[dict[str, Any]] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise AgentRunError(f"cleanup_handlers[{index}] 必须是对象。")
        handler = str(entry.get("handler") or "").strip()
        if not handler or not SOURCE_PATTERN.match(handler):
            raise AgentRunError(f"cleanup_handlers[{index}].handler 不合法。")
        payload = entry.get("payload") if entry.get("payload") is not None else {}
        if not isinstance(payload, dict):
            raise AgentRunError(f"cleanup_handlers[{index}].payload 必须是对象。")
        result.append({"handler": handler, "payload": dict(payload)})
    return result


def _normalize_context_attachments(
    context_attachments: Any,
    *,
    knowledge_dataset_ids: list[str] | None = None,
    knowledge_retrieval_mode: str = "",
) -> dict[str, dict[str, Any]] | None:
    has_explicit = context_attachments is not None
    has_legacy_kb = knowledge_dataset_ids is not None or bool(str(knowledge_retrieval_mode or "").strip())
    if not has_explicit and not has_legacy_kb:
        return None
    normalized: dict[str, dict[str, Any]] = {}
    if has_explicit:
        if not isinstance(context_attachments, dict):
            raise AgentRunError("context_attachments 必须是对象。")
        for raw_key, raw_value in context_attachments.items():
            key = str(raw_key or "").strip()
            if not key or not SOURCE_PATTERN.match(key):
                raise AgentRunError(f"context_attachments 键名不合法：{key!r}。")
            if raw_value in (None, {}):
                continue
            if not isinstance(raw_value, dict):
                raise AgentRunError(f"context_attachments.{key} 必须是对象。")
            normalized[key] = dict(raw_value)
    if has_legacy_kb:
        kb_entry = dict(normalized.get("knowledge") or {})
        if knowledge_dataset_ids is not None:
            if not isinstance(knowledge_dataset_ids, list):
                raise AgentRunError("knowledge_dataset_ids 必须是列表。")
            cleaned_ids = [str(item).strip() for item in knowledge_dataset_ids if str(item).strip()]
            kb_entry["dataset_ids"] = list(dict.fromkeys(cleaned_ids))
        mode = str(knowledge_retrieval_mode or "").strip()
        if mode:
            kb_entry["retrieval_mode"] = mode
        if kb_entry.get("dataset_ids"):
            normalized["knowledge"] = kb_entry
        else:
            normalized.pop("knowledge", None)
    return normalized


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
        execution = get_execution_config(include_secrets=True)
        run_target = _execution_target_for_runner(agent.runner)
        runner_meta: dict[str, Any] = {"key": agent.runner, "label": "默认直连", "vpn": False}
        vpn_info: dict[str, Any] | None = None
        is_global_check = project_id in (None, "")
        if execution.get("mode") == MODE_REMOTE_RUNNER:
            try:
                resolved_runner = resolve_runner_config(execution, run_target)
                runner_meta = {
                    "key": resolved_runner["key"],
                    "label": resolved_runner["label"],
                    "vpn": bool(resolved_runner.get("vpn")),
                }
            except TransportError as exc:
                return {"ok": False, "version": "", "error": f"Runner 不可用：{exc}", "runner": runner_meta}
            if runner_meta["vpn"]:
                vpn_service = get_service("vpn.egress")
                if vpn_service is not None:
                    raw_status = vpn_service.status()
                    if is_global_check:
                        vpn_info = {
                            "ready": bool(raw_status.get("enabled")) and bool(raw_status.get("ready")),
                            "node": str(raw_status.get("node") or ""),
                            "delay_ms": raw_status.get("delay_ms"),
                            "error": str(raw_status.get("error") or ""),
                        }
                    else:
                        ready = bool(raw_status.get("enabled")) and bool(raw_status.get("ready"))
                        vpn_info = {
                            "ready": ready,
                            "error": "" if ready else "VPN 出口不可用，请联系管理员检查。",
                        }
        try:
            argv = list(agent.provider.build_version_command(agent.executable))
            result = get_transport(execution, run_target).check(
                argv=argv,
                home=agent.home_dir,
                env=agent.env,
                timeout_seconds=20,
            )
        except TransportError as exc:
            payload: dict[str, Any] = {"ok": False, "version": "", "error": f"Runner 不可用：{exc}", "runner": runner_meta}
            if vpn_info is not None:
                payload["vpn"] = vpn_info
            return payload
        except Exception as exc:
            logger.exception("AI agent check failed: %s", agent_id)
            payload = {"ok": False, "version": "", "error": str(exc), "runner": runner_meta}
            if vpn_info is not None:
                payload["vpn"] = vpn_info
            return payload
        stdout = str(result.get("stdout") or "").strip()
        response_data: dict[str, Any] = {
            "ok": bool(result.get("ok")),
            "version": stdout.splitlines()[0] if stdout else "",
            "error": str(result.get("error") or result.get("stderr") or "").strip()[-2000:] if not result.get("ok") else "",
            "runner": runner_meta,
        }
        if vpn_info is not None:
            response_data["vpn"] = vpn_info
        if is_global_check and response_data["ok"] and callable(getattr(agent.provider, "build_auth_status_command", None)):
            from .auth_service import probe_agent_auth_status

            response_data["auth_status"] = probe_agent_auth_status(agent, execution)
        return response_data

    def list_agent_models(
        self,
        user,
        *,
        agent_id: str = "",
        project_id: Any = None,
        provider_key: str = "",
        runner: str | None = None,
        executable: str = "",
        home_dir: str = "",
        credentials: dict[str, Any] | None = None,
        secret_env: dict[str, Any] | None = None,
        env: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            if project_id in (None, ""):
                try:
                    check_platform_permission(user, "platform.plugin_manage")
                except PermissionDenied:
                    raise AgentRunError("获取全局 Agent 模型列表需要插件管理权限。", code="forbidden", status=403)
                agent = resolve_global_probe_context(
                    agent_id=agent_id,
                    provider_key=provider_key,
                    runner=runner,
                    executable=executable,
                    home_dir=home_dir,
                    credentials=credentials,
                    secret_env=secret_env,
                    env=env,
                    options=options,
                )
            else:
                project = _get_project(project_id)
                if not can_chat(user, project):
                    raise AgentRunError("没有 agent.chat 权限。", code="forbidden", status=403)
                agent = resolve_project_agent(project.id, agent_id, include_secrets=True)
        except AgentConfigError as exc:
            raise AgentRunError(str(exc), code="invalid", status=400)

        if agent.provider is None:
            return {"models": [], "source": "none", "error": agent.unavailable_reason}
        if not agent.metadata.get("supports_model_override"):
            return {"models": [], "source": "unsupported", "error": ""}

        def clean_models(raw_items: Any) -> list[str]:
            if not isinstance(raw_items, (list, tuple)):
                return []
            result: list[str] = []
            seen: set[str] = set()
            for item in raw_items:
                try:
                    name = validate_model_name(str(item or ""), "model")
                except AgentConfigError:
                    continue
                if name and name not in seen:
                    seen.add(name)
                    result.append(name)
            return result

        errors: list[str] = []
        execution = get_execution_config(include_secrets=True)
        run_target = _execution_target_for_runner(agent.runner)
        api_proxy_url: str | None = None
        vpn_blocked_message = ""
        if execution.get("mode") == MODE_REMOTE_RUNNER:
            try:
                runner_cfg = resolve_runner_config(execution, run_target)
            except TransportError as exc:
                runner_cfg = None
                errors.append(f"Runner 不可用：{exc}")
            if runner_cfg and runner_cfg.get("vpn"):
                vpn_service = get_service("vpn.egress")
                if vpn_service is not None:
                    api_proxy_url = vpn_service.proxy_url()
                    if not api_proxy_url:
                        vpn_blocked_message = "VPN 出口不可用，请在系统设置 → VPN 查看。"

        list_via_api = getattr(agent.provider, "list_models", None)
        if callable(list_via_api):
            if vpn_blocked_message:
                errors.append(vpn_blocked_message)
            else:
                try:
                    api_request: dict[str, Any] = {
                        "executable": agent.executable,
                        "env": dict(agent.env),
                        "options": dict(agent.options),
                        "timeout_seconds": 15,
                    }
                    if api_proxy_url:
                        api_request["proxy_url"] = api_proxy_url
                    api_models = clean_models(list_via_api(api_request))
                    if api_models:
                        return {"models": api_models, "source": "api", "error": ""}
                except Exception as exc:
                    errors.append(str(exc))

        build_list_cmd = getattr(agent.provider, "build_list_models_command", None)
        parse_output = getattr(agent.provider, "parse_models_output", None)
        if callable(build_list_cmd) and callable(parse_output):
            try:
                argv = build_list_cmd(agent.executable)
            except Exception as exc:
                argv = None
                errors.append(f"构造模型查询命令失败：{exc}")
            if argv:
                try:
                    check_res = get_transport(execution, run_target).check(
                        argv=list(argv),
                        home=agent.home_dir,
                        env=agent.env,
                        timeout_seconds=15,
                    )
                    if check_res.get("ok"):
                        models = clean_models(
                            parse_output(str(check_res.get("stdout") or ""), str(check_res.get("stderr") or ""))
                        )
                        if models:
                            return {"models": models, "source": "cli", "error": ""}
                        errors.append("CLI 未返回可用模型列表")
                    else:
                        detail = str(check_res.get("error") or check_res.get("stderr") or "").strip()
                        errors.append(detail[-500:] if detail else "CLI 查询模型列表失败")
                except TransportError as exc:
                    errors.append(f"Runner 不可用：{exc}")
                except Exception as exc:
                    logger.exception("AI provider %s CLI list models failed", agent.provider_key)
                    errors.append(f"CLI 查询模型异常：{exc}")

        return {
            "models": [],
            "source": "none",
            "error": "；".join(item for item in errors if item) or "未能从 AI 插件获取到模型列表，请检查凭证或 Runner 状态。",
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
        execution_mode: str = "",
        reasoning_effort: str = "",
        options: dict[str, Any] | None = None,
        source: str = "web",
        quota_pool: str = "",
        trusted_internal: bool = False,
        mcp_servers: list[dict[str, Any]] | None = None,
        prompt_prefix: str = "",
        context_attachments: dict[str, dict[str, Any]] | None = None,
        cleanup_handlers: list[dict[str, Any]] | None = None,
        caller_meta: dict[str, Any] | None = None,
        timeout_seconds: int | None = None,
        bypass_user_limit: bool = False,
        knowledge_dataset_ids: list[str] | None = None,
        knowledge_retrieval_mode: str = "",
        user_message_metadata: dict[str, Any] | None = None,
        defer_cleanup: bool = False,
        execution_target: str = "",
        relay_virtual_key: str = "",
    ) -> tuple[AgentRun, ChatSession]:
        clean_source = str(source or "web").strip()
        if not SOURCE_PATTERN.match(clean_source):
            raise AgentRunError("无效的 source（仅允许小写字母、数字、- 和 _，长度 1-32）。")
        clean_quota_pool = str(quota_pool or "").strip()
        if clean_quota_pool:
            if clean_quota_pool not in QUOTA_POOLS:
                raise AgentRunError("quota_pool 必须是 user 或 automation。")
            if clean_quota_pool == "automation" and not trusted_internal:
                raise AgentRunError("仅内部可信调用方可使用 automation 配额池。", code="forbidden", status=403)
        else:
            use_auto = trusted_internal and (bypass_user_limit or clean_source in LEGACY_AUTOMATION_SOURCES)
            clean_quota_pool = "automation" if use_auto else "user"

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
        if normalized_mcp_servers and not trusted_internal:
            try:
                check_platform_permission(user, "platform.plugin_manage")
            except PermissionDenied:
                raise AgentRunError("动态挂载 MCP 需要内部服务调用或平台插件管理权限。", code="forbidden", status=403)
        normalized_cleanup_handlers = _normalize_cleanup_handlers(cleanup_handlers) if trusted_internal else []
        parsed_attachments = _normalize_context_attachments(
            context_attachments,
            knowledge_dataset_ids=knowledge_dataset_ids,
            knowledge_retrieval_mode=knowledge_retrieval_mode,
        )
        project = _get_project(project_id)
        _check_permission(user, project, "agent.run")

        execution = get_execution_config()
        clean_caller_meta = (
            {key: value for key, value in caller_meta.items() if not str(key).startswith("_")}
            if isinstance(caller_meta, dict)
            else {}
        )
        if timeout_seconds not in (None, ""):
            try:
                parsed_timeout = int(timeout_seconds)
            except (TypeError, ValueError):
                raise AgentRunError("timeout_seconds 必须是正整数。")
            if parsed_timeout <= 0:
                raise AgentRunError("timeout_seconds 必须是正整数。")
            clean_caller_meta["timeout_seconds"] = min(parsed_timeout, execution["max_timeout_seconds"])

        prepared_cleanup_handlers: list[dict[str, Any]] = []
        try:
            with transaction.atomic():
                session = self._resolve_session(
                    user=user,
                    project=project,
                    agent_id=str(agent_id or "").strip(),
                    session_id=session_id,
                    external_session_key=str(external_session_key or "").strip(),
                    native_session_id=str(native_session_id or "").strip(),
                    source=clean_source,
                )
                try:
                    agent = resolve_project_agent(project.id, session.agent_id, include_secrets=False)
                except AgentConfigError as exc:
                    raise AgentRunError(str(exc), code="provider_unavailable", status=503)
                if not agent.available:
                    raise AgentRunError(agent.unavailable_reason, code="provider_unavailable", status=503)
                explicit_target = str(execution_target or "").strip() if trusted_internal else ""
                is_client_agent_target = explicit_target.startswith(CLIENT_AGENT_TARGET_PREFIX)
                if explicit_target and not is_client_agent_target:
                    raise AgentRunError(f"不支持的执行目标：{explicit_target}")
                if is_client_agent_target:
                    try:
                        parse_client_agent_target(explicit_target)
                    except TransportError as exc:
                        raise AgentRunError(str(exc)) from exc
                    run_target = explicit_target
                    try:
                        secret_agent = resolve_project_agent(project.id, session.agent_id, include_secrets=True)
                        resolve_relay_spec(secret_agent)
                    except (AgentConfigError, ValueError) as exc:
                        raise AgentRunError(str(exc), code="relay_unsupported", status=400) from exc
                    runner_key = str(agent.runner or "").strip()
                    if runner_key:
                        runners_map = execution.get("runners") if isinstance(execution.get("runners"), dict) else {}
                        runner_entry = runners_map.get(runner_key) if isinstance(runners_map.get(runner_key), dict) else None
                        needs_vpn = bool(runner_entry.get("vpn")) if runner_entry is not None else (runner_key == "vpn")
                        if needs_vpn:
                            vpn_service = get_service("vpn.egress")
                            if vpn_service is not None and not vpn_service.is_ready():
                                raise AgentRunError(
                                    "VPN 出口不可用，请在系统设置 → VPN 查看。",
                                    code="vpn_unavailable",
                                    status=503,
                                )
                else:
                    run_target = _execution_target_for_runner(agent.runner)
                    if execution.get("mode") == MODE_REMOTE_RUNNER:
                        try:
                            runner_cfg = resolve_runner_config(execution, run_target)
                        except TransportError as exc:
                            raise AgentRunError(f"Runner 不可用：{exc}", code="runner_unavailable", status=503)
                        if runner_cfg.get("vpn"):
                            vpn_service = get_service("vpn.egress")
                            if vpn_service is not None and not vpn_service.is_ready():
                                raise AgentRunError(
                                    "VPN 出口不可用，请在系统设置 → VPN 查看。",
                                    code="vpn_unavailable",
                                    status=503,
                                )

                if session_id:
                    previous_target = (
                        AgentRun.objects.filter(session=session)
                        .order_by("-id")
                        .values_list("execution_target", flat=True)
                        .first()
                    )
                    if previous_target and previous_target != run_target:
                        prev_is_client = previous_target.startswith(CLIENT_AGENT_TARGET_PREFIX)
                        if prev_is_client != is_client_agent_target or (prev_is_client and previous_target != run_target):
                            raise AgentRunError(
                                "当前会话已绑定固定执行目标，多轮对话期间不允许切换执行目标。",
                                code="execution_target_switch_forbidden",
                                status=400,
                            )

                try:
                    resolved_model = agent.resolve_model(model or session.model or "")
                    resolved_options, ignored_presets = agent.resolve_runtime_options(
                        execution_mode=execution_mode,
                        reasoning_effort=reasoning_effort,
                        options=options,
                    )
                except AgentConfigError as exc:
                    raise AgentRunError(str(exc))

                if is_client_agent_target:
                    dangerous_reason = find_dangerous_workspace_mode_reason(
                        agent.metadata,
                        execution_mode=execution_mode,
                        options=resolved_options,
                    )
                    if dangerous_reason and not project_allows_workspace_dangerous_mode(project.id):
                        raise AgentRunError(
                            f"当前项目未开启「允许在构建机上使用高权限模式」，禁止在客户端工作区使用高权限选项（{dangerous_reason}）。请改用 read_only / workspace_edit，或在项目设置 → AI 配置中开启。",
                            code="workspace_dangerous_mode_forbidden",
                            status=403,
                        )

                if AgentRun.objects.filter(session=session, status__in=AgentRun.ACTIVE_STATUSES).exists():
                    raise AgentRunError("该会话已有进行中的运行，请等待结束或先停止。", code="session_busy", status=409)
                active = AgentRun.objects.filter(status__in=AgentRun.ACTIVE_STATUSES)
                if active.count() >= execution["max_concurrency"]:
                    raise AgentRunError("AI Agent 并发已满，请稍后再试。", code="concurrency_limit", status=429)
                if clean_quota_pool == "automation":
                    project_auto_active = active.filter(project_id=project.id, quota_pool="automation").count()
                    if project_auto_active >= execution["max_automation_concurrency"]:
                        raise AgentRunError(
                            f"该项目自动化 AI 并发已满（最多 {execution['max_automation_concurrency']} 个），请稍后再试。",
                            code="concurrency_limit",
                            status=429,
                        )
                elif active.filter(user=user, quota_pool="user").count() >= execution["max_runs_per_user"]:
                    raise AgentRunError(
                        f"每人最多同时运行 {execution['max_runs_per_user']} 个 Agent，请等待已有运行结束。",
                        code="concurrency_limit",
                        status=429,
                    )

                self._lock_session_environment(session, agent, resolved_model)
                if parsed_attachments is not None:
                    session.context_attachments = dict(parsed_attachments)
                    kb_config = parsed_attachments.get("knowledge")
                    session.knowledge_dataset_ids = (
                        list(kb_config.get("dataset_ids") or []) if isinstance(kb_config, dict) else []
                    )
                effective_attachments = dict(session.context_attachments or {})
                if "knowledge" not in effective_attachments and session.knowledge_dataset_ids:
                    effective_attachments["knowledge"] = {"dataset_ids": list(session.knowledge_dataset_ids)}

                prompt_prefixes: list[str] = []
                clean_prompt_prefix = str(prompt_prefix or "").strip()
                if clean_prompt_prefix:
                    prompt_prefixes.append(clean_prompt_prefix)
                citations: list[dict[str, Any]] = []
                effective_timeout = int(clean_caller_meta.get("timeout_seconds") or agent.timeout_seconds)

                for provider_key, attachment_config in effective_attachments.items():
                    if not isinstance(attachment_config, dict) or not attachment_config:
                        continue
                    context_service = get_service(f"{CONTEXT_PROVIDER_SERVICE_PREFIX}{provider_key}")
                    prepare_fn = getattr(context_service, "prepare_run", None) if context_service is not None else None
                    if not callable(prepare_fn):
                        continue
                    try:
                        prepared = prepare_fn(
                            user=user,
                            project_id=project.id,
                            prompt=prompt,
                            agent_meta=agent.metadata,
                            config=attachment_config,
                            timeout_seconds=effective_timeout,
                        ) or {}
                    except Exception as exc:
                        logger.warning("AI run context provider %s prepare failed: %s", provider_key, exc)
                        continue
                    if not isinstance(prepared, dict):
                        continue
                    extra_cleanup = _normalize_cleanup_handlers(prepared.get("cleanup_handlers"))
                    prepared_cleanup_handlers.extend(extra_cleanup)
                    extra_mcp = prepared.get("mcp_servers")
                    if extra_mcp:
                        try:
                            normalized_mcp_servers.extend(validate_mcp_servers(extra_mcp))
                        except AgentConfigError as exc:
                            raise AgentRunError(str(exc))
                    prepared_prefix = str(prepared.get("prompt_prefix") or "").strip()
                    if prepared_prefix:
                        prompt_prefixes.append(prepared_prefix)
                    prepared_citations = prepared.get("citations")
                    if isinstance(prepared_citations, list) and prepared_citations:
                        citations.extend(item for item in prepared_citations if isinstance(item, dict))
                    prepared_meta = prepared.get("meta")
                    if isinstance(prepared_meta, dict):
                        for meta_key, meta_value in prepared_meta.items():
                            if not str(meta_key).startswith("_"):
                                clean_caller_meta[str(meta_key)] = meta_value

                if normalized_mcp_servers:
                    if not agent.metadata.get("supports_dynamic_mcp"):
                        raise AgentRunError(f"Agent {agent.name}（{agent.provider_key}）不支持按次动态挂载 MCP 服务。")
                    try:
                        normalized_mcp_servers = validate_mcp_servers(normalized_mcp_servers)
                    except AgentConfigError as exc:
                        raise AgentRunError(str(exc))

                if prompt_prefixes:
                    clean_caller_meta["_prompt_prefix"] = "\n\n".join(prompt_prefixes)
                if citations:
                    clean_caller_meta["_citations"] = citations
                if ignored_presets:
                    clean_caller_meta["ignored_presets"] = ignored_presets
                all_cleanup = normalized_cleanup_handlers + prepared_cleanup_handlers
                if all_cleanup:
                    clean_caller_meta["_cleanup_handlers"] = all_cleanup
                if trusted_internal and defer_cleanup:
                    clean_caller_meta["_defer_cleanup"] = True

                message_metadata = (
                    dict(user_message_metadata)
                    if trusted_internal and isinstance(user_message_metadata, dict)
                    else {}
                )
                user_message = ChatMessage.objects.create(
                    session=session,
                    role="user",
                    content=prompt,
                    metadata=message_metadata,
                )
                runtime_secrets_payload: dict[str, Any] = {}
                if normalized_mcp_servers:
                    runtime_secrets_payload["mcp_servers"] = normalized_mcp_servers
                clean_relay_key = str(relay_virtual_key or "").strip() if trusted_internal else ""
                if clean_relay_key:
                    runtime_secrets_payload["relay_virtual_key"] = clean_relay_key
                runtime_secrets_encrypted = (
                    encrypt_secret(json.dumps(runtime_secrets_payload, ensure_ascii=False))
                    if runtime_secrets_payload
                    else ""
                )
                run = AgentRun.objects.create(
                    session=session,
                    user=user,
                    project_id=project.id,
                    agent_id=agent.id,
                    provider=agent.provider_key,
                    model=resolved_model,
                    source=clean_source,
                    quota_pool=clean_quota_pool,
                    options=resolved_options,
                    user_message=user_message,
                    caller_meta=clean_caller_meta,
                    execution_target=run_target,
                    runtime_secrets_encrypted=runtime_secrets_encrypted,
                )
                if session.title in ("", "New Chat"):
                    session.title = _title_from_prompt(prompt)
                session.save()

                run_id = run.id
                transaction.on_commit(lambda: self._enqueue(run_id))
            return run, session
        except Exception:
            if prepared_cleanup_handlers:
                cleanup_run_resources({"_cleanup_handlers": prepared_cleanup_handlers})
            raise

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
            if source == "web" and session.source != "web":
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
            native_queryset = base.filter(agent_id=agent_id, native_session_id=native_session_id)
            if source == "web":
                native_queryset = native_queryset.filter(source="web")
            session = native_queryset.order_by("-id").first()
            if session is None:
                raise AgentRunError("找不到属于你的该原生会话。", code="not_found", status=404)
            return session

        if external_session_key:
            session = base.filter(agent_id=agent_id, external_session_key=external_session_key).first()
            if session is not None:
                if source == "web" and session.source != "web":
                    raise AgentRunError("会话不存在。", code="not_found", status=404)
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
                session = base.get(agent_id=agent_id, external_session_key=external_session_key)
                if source == "web" and session.source != "web":
                    raise AgentRunError("会话不存在。", code="not_found", status=404)
                return session

        return ChatSession.objects.create(user=user, project_id=project.id, agent_id=agent_id, source=source)

    @staticmethod
    def _lock_session_environment(session: ChatSession, agent: ResolvedAgent, model: str) -> None:
        if not session.provider:
            session.provider = agent.provider_key
        if not session.working_dir:
            session.working_dir = build_session_sandbox_dir(session.project_id or 0, session.id)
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

    def get_run_snapshot(self, *, run_id: Any, after_seq: int = 0) -> dict[str, Any] | None:
        run = (
            AgentRun.objects.select_related("assistant_message")
            .filter(id=int(run_id))
            .first()
        )
        if run is None:
            return None
        events = fetch_events_after(run.id, int(after_seq or 0))
        assistant_content = ""
        assistant_metadata: dict[str, Any] = {}
        if run.assistant_message is not None:
            assistant_content = run.assistant_message.content or ""
            assistant_metadata = dict(run.assistant_message.metadata or {})
        return {
            "id": run.id,
            "session_id": run.session_id,
            "agent_id": run.agent_id,
            "provider": run.provider,
            "model": run.model,
            "status": run.status,
            "error": run.error or "",
            "exit_code": run.exit_code,
            "usage": dict(run.usage or {}),
            "last_seq": run.last_seq,
            "assistant_content": assistant_content,
            "assistant_metadata": assistant_metadata,
            "events": events,
        }

    def _cancel_active_run(self, run: AgentRun) -> AgentRun:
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

    def cancel_run(self, *, user, run_id: Any) -> AgentRun:
        run = self.get_run(user=user, run_id=run_id)
        return self._cancel_active_run(run)

    def cancel_run_by_id(self, *, run_id: Any) -> bool:
        run = AgentRun.objects.filter(id=int(run_id)).first()
        if run is None:
            return False
        if run.status not in AgentRun.ACTIVE_STATUSES:
            return False
        self._cancel_active_run(run)
        return True


registry_service = AgentRegistryService()
runtime_service = AgentRuntimeService()
