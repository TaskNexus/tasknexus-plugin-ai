from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone
from pipeline.component_framework.component import Component
from pipeline.core.data.base import DataObject
from pipeline.core.flow.activity import Service, StaticIntervalGenerator
from pipeline.core.flow.io import (
    ArrayItemSchema,
    BooleanItemSchema,
    IntItemSchema,
    ObjectItemSchema,
    StringItemSchema,
)
from plugin_system.crypto import encrypt_secret
from plugin_system.sdk.services import get_service
from plugin_system.sdk.tasks import dispatch_task_waiting_interaction_hooks, get_site_url
from tasks.models import TaskInstance
from time_utils.utils import now
from users.models import PersonalAccessToken

PLATFORM_TOKEN_PREFIX = "tnpat_"
PLATFORM_TOKEN_NAME_PREFIX = "tn-platform-mcp:task:"
DEFAULT_INTERNAL_BACKEND_URL = "http://backend:8000"
VALID_INTERACTIVE_MODES = frozenset({"auto", "on_decision", "always"})
VALID_TIMEOUT_ACTIONS = frozenset({"approve_current", "reject"})
DEFAULT_HUMAN_WAIT_TIMEOUT_SECONDS = 300
MAX_HUMAN_WAIT_TIMEOUT_SECONDS = 300


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _as_bool(value: Any, default: bool = False) -> bool:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_optional_int(value: Any) -> int | None:
    text = _as_str(value)
    if not text:
        return None
    return int(text)


def _as_optional_dict(value: Any, name: str) -> dict[str, Any] | None:
    if value in (None, ""):
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"{name} 必须是 JSON 对象。")


def _as_optional_list(value: Any, name: str) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, str):
        parsed = json.loads(value)
        if isinstance(parsed, list):
            return parsed
    raise ValueError(f"{name} 必须是 JSON 数组。")


def cleanup_pipeline_platform_token(payload: dict[str, Any]) -> None:
    token_id = payload.get("platform_token_id")
    if not token_id:
        return
    PersonalAccessToken.objects.filter(
        id=int(token_id),
        name__startswith=PLATFORM_TOKEN_NAME_PREFIX,
    ).delete()


def _internal_backend_url() -> str:
    configured = str(os.environ.get("TASKNEXUS_INTERNAL_BACKEND_URL") or "").strip().rstrip("/")
    return configured or DEFAULT_INTERNAL_BACKEND_URL


def _issue_task_platform_token(user, task_id: int, timeout_seconds: int) -> tuple[str, int]:
    raw_token = f"{PLATFORM_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    instance = PersonalAccessToken.objects.create(
        user=user,
        name=f"{PLATFORM_TOKEN_NAME_PREFIX}{task_id}",
        token_hash=token_hash,
        token_last4=raw_token[-4:],
        expires_at=now() + timedelta(seconds=int(timeout_seconds) + 600),
    )
    return raw_token, instance.id


def _resolve_frontend_node_meta(root_task: TaskInstance, backend_node_id: str) -> tuple[str, str]:
    execution_data = root_task.execution_data if isinstance(root_task.execution_data, dict) else {}
    id_map = execution_data.get("id_map")
    frontend_node_id = ""
    if isinstance(id_map, dict):
        for front_id, back_id in id_map.items():
            if str(back_id) == str(backend_node_id):
                frontend_node_id = str(front_id)
                break
    node_name = ""
    snapshot = root_task.workflow_graph_snapshot if isinstance(root_task.workflow_graph_snapshot, dict) else {}
    graphs = snapshot.get("graphs") if isinstance(snapshot, dict) else None
    if isinstance(graphs, dict) and frontend_node_id:
        for graph in graphs.values():
            cells = graph.get("cells") if isinstance(graph, dict) else None
            if not isinstance(cells, list):
                continue
            for cell in cells:
                if isinstance(cell, dict) and str(cell.get("id") or "") == frontend_node_id:
                    cell_data = cell.get("data") if isinstance(cell.get("data"), dict) else {}
                    label = str(cell_data.get("label") or "").strip()
                    if label:
                        node_name = label
                        break
            if node_name:
                break
    return frontend_node_id, node_name or frontend_node_id or backend_node_id


class AiAgentRunService(Service):
    __need_schedule__ = True
    interval = StaticIntervalGenerator(3)

    def inputs_format(self):
        return [
            self.InputItem(
                name="Agent ID",
                key="agent_id",
                type="string",
                required=False,
                schema=StringItemSchema(description="留空使用项目默认 AI Agent"),
            ),
            self.InputItem(
                name="提示词",
                key="prompt",
                type="string",
                required=True,
                schema=StringItemSchema(description="发送给 AI Agent 的任务指令"),
            ),
            self.InputItem(
                name="模型",
                key="model",
                type="string",
                required=False,
                schema=StringItemSchema(description="可选，覆盖 Agent 默认模型"),
            ),
            self.InputItem(
                name="执行模式",
                key="execution_mode",
                type="string",
                required=False,
                schema=StringItemSchema(
                    description="可选跨厂商权限预设：default / read_only / workspace_edit / auto"
                ),
            ),
            self.InputItem(
                name="推理强度",
                key="reasoning_effort",
                type="string",
                required=False,
                schema=StringItemSchema(description="可选跨厂商推理强度预设：default / low / medium / high / max"),
            ),
            self.InputItem(
                name="运行选项",
                key="options",
                type="object",
                required=False,
                schema=ObjectItemSchema(description="可选，透传厂商原生运行期 options（JSON 对象）", property_schemas={}),
            ),
            self.InputItem(
                name="动态 MCP 列表",
                key="mcp_servers",
                type="array",
                required=False,
                schema=ArrayItemSchema(
                    description="可选，按次挂载的 HTTP MCP 服务列表",
                    item_schema=ObjectItemSchema(description="MCP 服务配置", property_schemas={}),
                ),
            ),
            self.InputItem(
                name="外部会话键",
                key="external_session_key",
                type="string",
                required=False,
                schema=StringItemSchema(description="可选，用于同一流水线多节点复用上下文"),
            ),
            self.InputItem(
                name="挂载平台 MCP",
                key="enable_platform_mcp",
                type="boolean",
                required=False,
                schema=BooleanItemSchema(description="开启后为本次运行临时签发任务令牌并挂载 TaskNexus 平台 MCP"),
            ),
            self.InputItem(
                name="平台 MCP 工具白名单",
                key="platform_mcp_tools",
                type="string",
                required=False,
                schema=StringItemSchema(
                    description="可选，逗号分隔的平台 MCP 工具名或 * 通配符（如 autotest_perf_*）；留空暴露全部工具"
                ),
            ),
            self.InputItem(
                name="在客户端工作区本地运行 CLI",
                key="run_in_workspace",
                type="boolean",
                required=False,
                schema=BooleanItemSchema(
                    description="开启后直接在当前客户端工作区目录运行本地官方 CLI，模型请求经后端 AI 中转站网关转发"
                ),
            ),
            self.InputItem(
                name="自动化测试真机 ID",
                key="autotest_device_id",
                type="string",
                required=False,
                schema=StringItemSchema(description="可选，指定 Android 真机 ID 自动签发短期租约并挂载 gat 真机 MCP"),
            ),
            self.InputItem(
                name="人工确认模式",
                key="interactive_mode",
                type="string",
                required=False,
                schema=StringItemSchema(description="auto（全自动）/ on_decision（按需人工确认）/ always（总是人工确认）"),
            ),
            self.InputItem(
                name="人工等待超时（秒）",
                key="human_wait_timeout_seconds",
                type="int",
                required=False,
                schema=IntItemSchema(description="等待人工确认的最长时间（秒），默认 300，最大 300"),
            ),
            self.InputItem(
                name="等待超时处理策略",
                key="timeout_action",
                type="string",
                required=False,
                schema=StringItemSchema(description="approve_current（超时按当前方案自动通过）/ reject（超时驳回）"),
            ),
            self.InputItem(
                name="超时时间（秒）",
                key="timeout_seconds",
                type="int",
                required=False,
                schema=IntItemSchema(description="可选，单次运行超时时间（秒）"),
            ),
            self.InputItem(
                name="运行失败时阻断流程",
                key="fail_on_error",
                type="boolean",
                required=False,
                schema=BooleanItemSchema(description="默认开启；关闭时即使 AI 运行失败也继续后续节点"),
            ),
        ]

    def outputs_format(self):
        return [
            self.OutputItem(
                name="运行 ID",
                key="run_id",
                type="int",
                schema=IntItemSchema(description="创建的 AgentRun ID"),
            ),
            self.OutputItem(
                name="会话 ID",
                key="session_id",
                type="int",
                schema=IntItemSchema(description="关联的 ChatSession ID"),
            ),
            self.OutputItem(
                name="对话页面链接",
                key="chat_url",
                type="string",
                schema=StringItemSchema(description="节点运行期多轮对话页面路由"),
            ),
            self.OutputItem(
                name="交互状态",
                key="interaction_state",
                type="string",
                schema=StringItemSchema(description="running / waiting_human / approved / rejected / completed / failed / cancelled"),
            ),
            self.OutputItem(
                name="决策备注",
                key="decision_comment",
                type="string",
                schema=StringItemSchema(description="人工确认或超时的备注说明"),
            ),
            self.OutputItem(
                name="决策来源",
                key="decision_source",
                type="string",
                schema=StringItemSchema(description="human / timeout / 空字符串"),
            ),
            self.OutputItem(
                name="对话轮数",
                key="turn_count",
                type="int",
                schema=IntItemSchema(description="本节点累计对话轮次"),
            ),
            self.OutputItem(
                name="原生会话 ID",
                key="native_session_id",
                type="string",
                schema=StringItemSchema(description="CLI 原生会话 ID"),
            ),
            self.OutputItem(
                name="运行状态",
                key="status",
                type="string",
                schema=StringItemSchema(description="succeeded / failed / cancelled / timeout / rejected"),
            ),
            self.OutputItem(
                name="AI 回复内容",
                key="content",
                type="string",
                schema=StringItemSchema(description="AI Agent 最终输出的助手正文"),
            ),
            self.OutputItem(
                name="用量统计",
                key="usage",
                type="object",
                schema=ObjectItemSchema(description="Token 与耗时统计", property_schemas={}),
            ),
            self.OutputItem(
                name="错误信息",
                key="error",
                type="string",
                schema=StringItemSchema(description="运行失败时的错误说明"),
            ),
        ]

    def execute(self, data: DataObject, parent_data: DataObject) -> bool:
        from tasknexus_ai.config_schema import AgentConfigError, resolve_project_agent
        from tasknexus_ai.models import AiVirtualKey, PipelineNodeSession
        from tasknexus_ai.services import AgentRunError, runtime_service
        from tasknexus_ai.services.relay_gateway import virtual_key_service
        from tasknexus_ai.services.relay_specs import resolve_relay_spec
        from tasknexus_ai.services.runtime import cleanup_run_resources

        root_task = (
            TaskInstance.objects.select_related("workflow__project", "created_by")
            .filter(pipeline_id=self.root_pipeline_id)
            .first()
        )
        if root_task is None or root_task.workflow is None or root_task.workflow.project is None:
            data.outputs.ex_data = "未找到所属项目或根任务实例，无法启动 AI Agent 节点。"
            return False
        if root_task.created_by is None:
            data.outputs.ex_data = "根任务缺少触发用户，无法启动 AI Agent 节点。"
            return False

        project = root_task.workflow.project
        user = root_task.created_by
        prompt = _as_str(data.get_one_of_inputs("prompt"))
        if not prompt:
            data.outputs.ex_data = "提示词 prompt 不能为空。"
            return False

        try:
            timeout_seconds = _as_optional_int(data.get_one_of_inputs("timeout_seconds"))
            autotest_device_id = _as_optional_int(data.get_one_of_inputs("autotest_device_id"))
            runtime_options = _as_optional_dict(data.get_one_of_inputs("options"), "options")
            custom_mcp_servers = _as_optional_list(data.get_one_of_inputs("mcp_servers"), "mcp_servers")
            raw_wait = _as_optional_int(data.get_one_of_inputs("human_wait_timeout_seconds"))
        except (ValueError, json.JSONDecodeError) as exc:
            data.outputs.ex_data = f"节点输入参数格式错误：{exc}"
            return False

        interactive_mode = _as_str(data.get_one_of_inputs("interactive_mode")) or PipelineNodeSession.MODE_AUTO
        if interactive_mode not in VALID_INTERACTIVE_MODES:
            data.outputs.ex_data = f"无效的人工确认模式 interactive_mode：{interactive_mode}"
            return False
        timeout_action = _as_str(data.get_one_of_inputs("timeout_action")) or PipelineNodeSession.TIMEOUT_APPROVE_CURRENT
        if timeout_action not in VALID_TIMEOUT_ACTIONS:
            data.outputs.ex_data = f"无效的超时处理策略 timeout_action：{timeout_action}"
            return False
        human_wait_timeout = (
            max(1, min(raw_wait, MAX_HUMAN_WAIT_TIMEOUT_SECONDS))
            if raw_wait is not None
            else DEFAULT_HUMAN_WAIT_TIMEOUT_SECONDS
        )

        effective_ttl = (timeout_seconds if (timeout_seconds and timeout_seconds > 0) else 1800) + human_wait_timeout
        mcp_servers: list[dict[str, Any]] = list(custom_mcp_servers)
        cleanup_handlers: list[dict[str, Any]] = []
        capabilities: list[str] = []
        caller_meta: dict[str, Any] = {
            "pipeline_id": str(self.root_pipeline_id or ""),
            "task_id": root_task.id,
            "node_id": str(getattr(self, "id", "") or ""),
        }

        run_in_workspace = _as_bool(data.get_one_of_inputs("run_in_workspace"), default=False) or _as_bool(
            data.get_one_of_inputs("enable_workspace_mcp"),
            default=False,
        )
        execution_target = ""
        raw_relay_key = ""
        workspace_id: int | None = None
        site_url = get_site_url() if run_in_workspace else ""
        backend_node_id = str(getattr(self, "id", "") or "")
        requested_agent_id = _as_str(data.get_one_of_inputs("agent_id"))

        try:
            if run_in_workspace:
                if not site_url:
                    raise AgentRunError(
                        "未配置平台对外站点地址（site_url），无法为构建机生成 AI 中转站和平台 MCP 地址。",
                        code="site_url_missing",
                        status=400,
                    )
                task_runner_service = get_service("client_agent.task_runner")
                if task_runner_service is None:
                    raise AgentRunError("客户端代理任务调度服务未就绪。", code="provider_unavailable", status=503)
                scope_pipeline_id = str(getattr(self, "top_pipeline_id", "") or self.root_pipeline_id or "")
                workspace_target = task_runner_service.resolve_workspace_for_pipeline(
                    root_task,
                    scope_pipeline_id,
                    str(self.root_pipeline_id or ""),
                )
                if workspace_target is None:
                    raise AgentRunError(
                        "当前任务未持有活跃的客户端工作区，无法在客户端工作区本地运行 CLI。",
                        code="workspace_missing",
                        status=400,
                    )
                if workspace_target.get("agent_status") != "ONLINE":
                    raise AgentRunError(
                        f"客户端代理 {workspace_target.get('agent_name') or workspace_target.get('agent_id')} 当前离线，无法执行本地 CLI 任务。",
                        code="agent_offline",
                        status=503,
                    )
                try:
                    resolved_agent = resolve_project_agent(project.id, requested_agent_id, include_secrets=True)
                    resolve_relay_spec(resolved_agent)
                except (AgentConfigError, ValueError) as exc:
                    raise AgentRunError(str(exc), code="relay_unsupported", status=400) from exc

                raw_relay_key, vk_instance = virtual_key_service.issue_virtual_key(
                    user=user,
                    project_id=project.id,
                    name=f"pipeline-task-{root_task.id}-node-{backend_node_id}"[:128],
                    key_type=AiVirtualKey.KEY_TYPE_EPHEMERAL,
                    agent_id=resolved_agent.id,
                    rpm_limit=120,
                    ttl_seconds=effective_ttl + 600,
                    metadata={
                        "task_id": root_task.id,
                        "pipeline_id": str(self.root_pipeline_id or ""),
                        "node_id": backend_node_id,
                    },
                    skip_permission_check=True,
                )
                cleanup_handlers.append(
                    {
                        "handler": "ai_relay_lease",
                        "payload": {"virtual_key_id": vk_instance.id},
                    }
                )
                workspace_id = workspace_target.get("workspace_id")
                execution_target = f"client_agent:{workspace_target['agent_id']}:{workspace_target['workspace_name']}"
                caller_meta["workspace_agent_id"] = workspace_target["agent_id"]
                caller_meta["workspace_agent_name"] = workspace_target["agent_name"]
                caller_meta["workspace_name"] = workspace_target["workspace_name"]
                if workspace_id is not None:
                    caller_meta["workspace_id"] = workspace_id
                caller_meta["relay_virtual_key_id"] = vk_instance.id
                capabilities.append(
                    f"客户端工作区 CLI ({workspace_target['agent_name']}/{workspace_target['workspace_name']})"
                )

            if _as_bool(data.get_one_of_inputs("enable_platform_mcp"), default=False):
                raw_token, token_id = _issue_task_platform_token(user, root_task.id, effective_ttl)
                caller_meta["platform_token_id"] = token_id
                cleanup_handlers.append(
                    {
                        "handler": "pipeline_platform_token",
                        "payload": {"platform_token_id": token_id},
                    }
                )
                platform_mcp_url = f"{site_url}/mcp" if run_in_workspace else f"{_internal_backend_url()}/mcp"
                platform_mcp_headers = {"Authorization": f"Bearer {raw_token}"}
                platform_mcp_tools = _as_str(data.get_one_of_inputs("platform_mcp_tools"))
                if platform_mcp_tools:
                    platform_mcp_headers["X-TaskNexus-MCP-Tools"] = platform_mcp_tools
                mcp_servers.append(
                    {
                        "name": "tasknexus",
                        "transport": "http",
                        "url": platform_mcp_url,
                        "headers": platform_mcp_headers,
                    }
                )
                capabilities.append("平台 MCP")

            if autotest_device_id is not None:
                device_mcp_service = get_service("autotest.device_mcp")
                if device_mcp_service is None:
                    raise AgentRunError("自动化测试插件未启用，无法挂载真机 MCP。", code="provider_unavailable", status=503)
                lease = device_mcp_service.issue_lease(
                    user,
                    autotest_device_id,
                    ttl_seconds=effective_ttl + 300,
                )
                caller_meta["autotest_device_id"] = autotest_device_id
                caller_meta["autotest_lease_id"] = lease["lease_id"]
                cleanup_handlers.append(
                    {
                        "handler": "autotest",
                        "payload": {"lease_id": lease["lease_id"]},
                    }
                )
                mcp_servers.append(
                    {
                        "name": "gat",
                        "transport": "http",
                        "url": lease["mcp_url"],
                        "headers": {"Authorization": f"Bearer {lease['token']}"},
                    }
                )
                capabilities.append(f"真机 MCP #{autotest_device_id}")

            execution_mode = _as_str(data.get_one_of_inputs("execution_mode"))
            if run_in_workspace and not execution_mode:
                execution_mode = "read_only"
            reasoning_effort = _as_str(data.get_one_of_inputs("reasoning_effort"))

            run, session = runtime_service.start_run(
                user=user,
                project_id=project.id,
                prompt=prompt,
                agent_id=requested_agent_id,
                model=_as_str(data.get_one_of_inputs("model")),
                execution_mode=execution_mode,
                reasoning_effort=reasoning_effort,
                options=runtime_options,
                external_session_key=_as_str(data.get_one_of_inputs("external_session_key")),
                source="pipeline",
                quota_pool="automation",
                trusted_internal=True,
                mcp_servers=mcp_servers or None,
                cleanup_handlers=None,
                caller_meta=caller_meta,
                timeout_seconds=timeout_seconds,
                defer_cleanup=True,
                execution_target=execution_target,
                relay_virtual_key=raw_relay_key,
            )

            frontend_node_id, node_name = _resolve_frontend_node_meta(root_task, backend_node_id)
            node_runtime_payload: dict[str, Any] = {}
            if mcp_servers:
                node_runtime_payload["mcp_servers"] = mcp_servers
            if execution_target:
                node_runtime_payload["execution_target"] = execution_target
            if raw_relay_key:
                node_runtime_payload["relay_virtual_key"] = raw_relay_key
            if workspace_id is not None:
                node_runtime_payload["workspace_id"] = workspace_id
            node_runtime_encrypted = (
                encrypt_secret(json.dumps(node_runtime_payload, ensure_ascii=False))
                if node_runtime_payload
                else ""
            )
            PipelineNodeSession.objects.update_or_create(
                session=session,
                defaults={
                    "project_id": project.id,
                    "task_id": root_task.id,
                    "root_pipeline_id": str(self.root_pipeline_id or ""),
                    "backend_node_id": backend_node_id,
                    "frontend_node_id": frontend_node_id,
                    "node_name": node_name,
                    "current_run": run,
                    "state": PipelineNodeSession.STATE_RUNNING,
                    "interactive_mode": interactive_mode,
                    "turn_count": 1,
                    "human_wait_timeout_seconds": human_wait_timeout,
                    "wait_deadline": None,
                    "timeout_action": timeout_action,
                    "decision_summary": "",
                    "decision_comment": "",
                    "decided_by": None,
                    "decided_at": None,
                    "decision_source": "",
                    "node_runtime_encrypted": node_runtime_encrypted,
                    "cleanup_handlers": cleanup_handlers,
                    "capabilities": capabilities,
                    "execution_mode": execution_mode,
                    "reasoning_effort": reasoning_effort,
                    "timeout_seconds": timeout_seconds,
                    "cleaned_up": False,
                },
            )
        except Exception as exc:
            cleanup_run_resources({"_cleanup_handlers": cleanup_handlers}, force=True)
            data.outputs.ex_data = getattr(exc, "message", None) or getattr(exc, "detail", None) or str(exc)
            return False

        chat_url = f"/ai/sessions/{session.id}"
        data.set_outputs("run_id", run.id)
        data.set_outputs("session_id", session.id)
        data.set_outputs("chat_url", chat_url)
        data.set_outputs("interaction_state", "running")
        data.set_outputs("decision_comment", "")
        data.set_outputs("decision_source", "")
        data.set_outputs("turn_count", 1)
        data.set_outputs("native_session_id", session.native_session_id or "")
        data.set_outputs("status", run.status)
        data.set_outputs("content", "")
        data.set_outputs("usage", {})
        data.set_outputs("error", "")
        return True

    def _enter_waiting_human(
        self,
        data: DataObject,
        node_session,
        *,
        summary: str,
        run,
        content: str,
    ) -> bool:
        from tasknexus_ai.models import PipelineNodeSession

        wait_deadline = timezone.now() + timedelta(seconds=node_session.human_wait_timeout_seconds)
        node_session.state = PipelineNodeSession.STATE_WAITING_HUMAN
        node_session.decision_summary = str(summary or "")[:2000]
        node_session.wait_deadline = wait_deadline
        node_session.save(update_fields=["state", "decision_summary", "wait_deadline", "updated_at"])

        root_task = (
            TaskInstance.objects.select_related("workflow__project", "created_by")
            .filter(id=node_session.task_id)
            .first()
        )
        chat_url = f"/ai/sessions/{node_session.session_id}"
        if root_task is not None:
            dispatch_task_waiting_interaction_hooks(
                root_task,
                node_session.backend_node_id,
                node_session.node_name or "AI Agent 节点",
                node_session.decision_summary,
                chat_url,
            )

        data.set_outputs("run_id", run.id if run else data.get_one_of_outputs("run_id"))
        data.set_outputs("status", run.status if run else "succeeded")
        data.set_outputs("native_session_id", node_session.session.native_session_id or "")
        data.set_outputs("content", content)
        data.set_outputs("usage", (run.usage or {}) if run else {})
        data.set_outputs("error", (run.error or "") if run else "")
        data.set_outputs("interaction_state", "waiting_human")
        data.set_outputs("turn_count", node_session.turn_count)
        return True

    def _finish_terminal_node_session(self, data: DataObject, node_session) -> bool:
        from tasknexus_ai.models import PipelineNodeSession
        from tasknexus_ai.services.pipeline_sessions import (
            cleanup_pipeline_node_session,
            resolve_latest_assistant_content,
        )

        cleanup_pipeline_node_session(node_session)
        run = node_session.current_run
        content = resolve_latest_assistant_content(node_session)
        usage = (run.usage or {}) if run else {}
        data.set_outputs("run_id", run.id if run else data.get_one_of_outputs("run_id"))
        data.set_outputs("native_session_id", node_session.session.native_session_id or "")
        data.set_outputs("content", content)
        data.set_outputs("usage", usage)
        data.set_outputs("decision_comment", node_session.decision_comment or "")
        data.set_outputs("decision_source", node_session.decision_source or "")
        data.set_outputs("turn_count", node_session.turn_count)

        if node_session.state == PipelineNodeSession.STATE_APPROVED:
            data.set_outputs("status", "succeeded")
            data.set_outputs("error", "")
            data.set_outputs("interaction_state", "approved")
            self.finish_schedule()
            return True

        if node_session.state == PipelineNodeSession.STATE_COMPLETED:
            data.set_outputs("status", "succeeded")
            data.set_outputs("error", "")
            data.set_outputs("interaction_state", "completed")
            self.finish_schedule()
            return True

        if node_session.state == PipelineNodeSession.STATE_REJECTED:
            reason = node_session.decision_comment or (
                "等待人工确认超时，节点按策略驳回。"
                if node_session.decision_source == PipelineNodeSession.DECISION_SOURCE_TIMEOUT
                else "人工审核已驳回当前 AI 方案。"
            )
            data.set_outputs("status", "rejected")
            data.set_outputs("error", reason)
            data.set_outputs("interaction_state", "rejected")
            data.outputs.ex_data = reason
            self.finish_schedule()
            return False

        if node_session.state == PipelineNodeSession.STATE_CANCELLED:
            data.set_outputs("status", "cancelled")
            data.set_outputs("error", "AI 节点会话已取消。")
            data.set_outputs("interaction_state", "cancelled")
            data.outputs.ex_data = "AI 节点会话已取消。"
            self.finish_schedule()
            return False

        error_text = (run.error if run else "") or "AI Agent 运行失败。"
        data.set_outputs("status", run.status if run else "failed")
        data.set_outputs("error", error_text)
        data.set_outputs("interaction_state", "failed")
        self.finish_schedule()
        fail_on_error = _as_bool(data.get_one_of_inputs("fail_on_error"), default=True)
        if fail_on_error:
            data.outputs.ex_data = error_text
            return False
        return True

    def schedule(self, data: DataObject, parent_data: DataObject, callback_data=None) -> bool:
        from tasknexus_ai.models import AgentRun, PipelineNodeSession
        from tasknexus_ai.services.pipeline_sessions import (
            extract_decision_signal,
            resolve_latest_assistant_content,
        )
        from tasknexus_ai.services.runtime import cleanup_run_resources

        session_id = data.get_one_of_outputs("session_id")
        node_session = (
            PipelineNodeSession.objects.select_related(
                "session",
                "current_run",
                "current_run__assistant_message",
            )
            .filter(session_id=session_id)
            .first()
            if session_id
            else None
        )

        if node_session is None:
            run_id = data.get_one_of_outputs("run_id")
            run = AgentRun.objects.select_related("session", "assistant_message").filter(id=run_id).first()
            if run is None:
                data.outputs.ex_data = f"AI 运行记录不存在：{run_id}"
                return False
            if run.status in AgentRun.ACTIVE_STATUSES:
                return True
            cleanup_run_resources(run.caller_meta, force=True)
            content = (
                run.assistant_message.content or ""
                if run.assistant_message and run.assistant_message.role == "assistant"
                else ""
            )
            data.set_outputs("status", run.status)
            data.set_outputs("native_session_id", run.session.native_session_id or "")
            data.set_outputs("content", content)
            data.set_outputs("usage", run.usage or {})
            data.set_outputs("error", run.error or "")
            self.finish_schedule()
            fail_on_error = _as_bool(data.get_one_of_inputs("fail_on_error"), default=True)
            if fail_on_error and run.status != AgentRun.STATUS_SUCCEEDED:
                data.outputs.ex_data = run.error or f"AI Agent 运行失败（状态：{run.status}）。"
                return False
            return True

        if node_session.state in PipelineNodeSession.TERMINAL_STATES:
            return self._finish_terminal_node_session(data, node_session)

        if node_session.state == PipelineNodeSession.STATE_WAITING_HUMAN:
            if node_session.wait_deadline and timezone.now() >= node_session.wait_deadline:
                with transaction.atomic():
                    locked = (
                        PipelineNodeSession.objects.select_for_update(of=("self",))
                        .select_related("session", "current_run", "current_run__assistant_message")
                        .get(id=node_session.id)
                    )
                    if locked.state == PipelineNodeSession.STATE_WAITING_HUMAN:
                        if locked.timeout_action == PipelineNodeSession.TIMEOUT_REJECT:
                            locked.state = PipelineNodeSession.STATE_REJECTED
                            locked.decision_comment = "等待人工确认超时，已按策略自动驳回。"
                        else:
                            locked.state = PipelineNodeSession.STATE_APPROVED
                            locked.decision_comment = "等待人工确认超时，已按当前方案自动通过。"
                        locked.decision_source = PipelineNodeSession.DECISION_SOURCE_TIMEOUT
                        locked.decided_at = timezone.now()
                        locked.wait_deadline = None
                        locked.save(
                            update_fields=[
                                "state",
                                "decision_comment",
                                "decision_source",
                                "decided_at",
                                "wait_deadline",
                                "updated_at",
                            ]
                        )
                    node_session = locked
                if node_session.state in PipelineNodeSession.TERMINAL_STATES:
                    return self._finish_terminal_node_session(data, node_session)
            data.set_outputs("interaction_state", "waiting_human")
            data.set_outputs("turn_count", node_session.turn_count)
            return True

        run = node_session.current_run
        if run is None:
            node_session.state = PipelineNodeSession.STATE_FAILED
            node_session.save(update_fields=["state", "updated_at"])
            return self._finish_terminal_node_session(data, node_session)

        if run.status in AgentRun.ACTIVE_STATUSES:
            data.set_outputs("run_id", run.id)
            data.set_outputs("status", run.status)
            data.set_outputs("interaction_state", "running")
            data.set_outputs("turn_count", node_session.turn_count)
            return True

        content = resolve_latest_assistant_content(node_session)
        if run.status != AgentRun.STATUS_SUCCEEDED:
            if node_session.interactive_mode == PipelineNodeSession.MODE_AUTO:
                node_session.state = PipelineNodeSession.STATE_FAILED
                node_session.save(update_fields=["state", "updated_at"])
                return self._finish_terminal_node_session(data, node_session)
            summary = f"本轮 AI 运行未成功（{run.status}）：{run.error or '可切换模型或补充指令重试，或直接驳回。'}"
            return self._enter_waiting_human(data, node_session, summary=summary, run=run, content=content)

        if node_session.interactive_mode == PipelineNodeSession.MODE_AUTO:
            node_session.state = PipelineNodeSession.STATE_COMPLETED
            node_session.save(update_fields=["state", "updated_at"])
            return self._finish_terminal_node_session(data, node_session)

        parsed_ok, needs_decision, parsed_summary = extract_decision_signal(content)
        if node_session.interactive_mode == PipelineNodeSession.MODE_ALWAYS:
            summary = parsed_summary or content[:300] or "AI 已产出本轮方案，请进入多轮对话确认或继续讨论。"
            return self._enter_waiting_human(data, node_session, summary=summary, run=run, content=content)

        if not parsed_ok:
            return self._enter_waiting_human(
                data,
                node_session,
                summary="AI 输出未能解析为标准 JSON，请进入多轮对话审阅并确认或补充指令。",
                run=run,
                content=content,
            )
        if needs_decision:
            summary = parsed_summary or content[:300] or "AI 标记当前方案需要人工决策，请进入多轮对话确认。"
            return self._enter_waiting_human(data, node_session, summary=summary, run=run, content=content)

        node_session.state = PipelineNodeSession.STATE_COMPLETED
        node_session.save(update_fields=["state", "updated_at"])
        return self._finish_terminal_node_session(data, node_session)


class AiAgentRunComponent(Component):
    name = "运行 AI Agent"
    code = "ai_agent_run"
    category = "AI"
    bound_service = AiAgentRunService
    version = "1.0"
    description = "在工作流中调用项目配置的 AI Agent，支持模型选择、客户端工作区本地 CLI 运行（经 AI 中转站转发）与运行期人工多轮对话确认。"
    icon = "icon-[ri--sparkling-2-line]"
