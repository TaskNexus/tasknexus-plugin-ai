from __future__ import annotations

import hashlib
import os
import secrets
from datetime import timedelta
from typing import Any

from pipeline.component_framework.component import Component
from pipeline.core.data.base import DataObject
from pipeline.core.flow.activity import Service, StaticIntervalGenerator
from pipeline.core.flow.io import (
    BooleanItemSchema,
    IntItemSchema,
    ObjectItemSchema,
    StringItemSchema,
)
from plugin_system.sdk.services import get_service
from tasks.models import TaskInstance
from time_utils.utils import now
from users.models import PersonalAccessToken

PLATFORM_TOKEN_PREFIX = "tnpat_"
PLATFORM_TOKEN_NAME_PREFIX = "tn-platform-mcp:task:"
DEFAULT_INTERNAL_BACKEND_URL = "http://backend:8000"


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
                name="自动化测试真机 ID",
                key="autotest_device_id",
                type="string",
                required=False,
                schema=StringItemSchema(description="可选，指定 Android 真机 ID 自动签发短期租约并挂载 gat 真机 MCP"),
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
                name="原生会话 ID",
                key="native_session_id",
                type="string",
                schema=StringItemSchema(description="CLI 原生会话 ID"),
            ),
            self.OutputItem(
                name="运行状态",
                key="status",
                type="string",
                schema=StringItemSchema(description="succeeded / failed / cancelled / timeout"),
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
        from tasknexus_ai.services import AgentRunError, runtime_service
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
        except ValueError:
            data.outputs.ex_data = "timeout_seconds 或 autotest_device_id 必须是整数。"
            return False

        effective_ttl = timeout_seconds if (timeout_seconds and timeout_seconds > 0) else 1800
        mcp_servers: list[dict[str, Any]] = []
        caller_meta: dict[str, Any] = {
            "pipeline_id": str(self.root_pipeline_id or ""),
            "task_id": root_task.id,
            "node_id": str(getattr(self, "id", "") or ""),
        }

        try:
            if _as_bool(data.get_one_of_inputs("enable_platform_mcp"), default=False):
                raw_token, token_id = _issue_task_platform_token(user, root_task.id, effective_ttl)
                caller_meta["platform_token_id"] = token_id
                mcp_servers.append(
                    {
                        "name": "tasknexus",
                        "transport": "http",
                        "url": f"{_internal_backend_url()}/mcp",
                        "headers": {"Authorization": f"Bearer {raw_token}"},
                    }
                )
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
                mcp_servers.append(
                    {
                        "name": "gat",
                        "transport": "http",
                        "url": lease["mcp_url"],
                        "headers": {"Authorization": f"Bearer {lease['token']}"},
                    }
                )

            run, session = runtime_service.start_run(
                user=user,
                project_id=project.id,
                prompt=prompt,
                agent_id=_as_str(data.get_one_of_inputs("agent_id")),
                model=_as_str(data.get_one_of_inputs("model")),
                external_session_key=_as_str(data.get_one_of_inputs("external_session_key")),
                source="pipeline",
                mcp_servers=mcp_servers or None,
                caller_meta=caller_meta,
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            cleanup_run_resources(caller_meta)
            data.outputs.ex_data = getattr(exc, "message", None) or getattr(exc, "detail", None) or str(exc)
            return False

        data.set_outputs("run_id", run.id)
        data.set_outputs("session_id", session.id)
        data.set_outputs("native_session_id", session.native_session_id or "")
        data.set_outputs("status", run.status)
        data.set_outputs("content", "")
        data.set_outputs("usage", {})
        data.set_outputs("error", "")
        return True

    def schedule(self, data: DataObject, parent_data: DataObject, callback_data=None) -> bool:
        from tasknexus_ai.models import AgentRun
        from tasknexus_ai.services.runtime import cleanup_run_resources

        run_id = data.get_one_of_outputs("run_id")
        run = AgentRun.objects.select_related("session", "assistant_message").filter(id=run_id).first()
        if run is None:
            data.outputs.ex_data = f"AI 运行记录不存在：{run_id}"
            return False

        if run.status in AgentRun.ACTIVE_STATUSES:
            return True

        cleanup_run_resources(run.caller_meta)
        content = ""
        if run.assistant_message and run.assistant_message.role == "assistant":
            content = run.assistant_message.content or ""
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


class AiAgentRunComponent(Component):
    name = "运行 AI Agent"
    code = "ai_agent_run"
    category = "AI"
    bound_service = AiAgentRunService
    version = "1.0"
    description = "在工作流中调用项目配置的 AI Agent，可选按次挂载平台 MCP 或自动化测试真机 MCP。"
    icon = "icon-[ri--sparkling-2-line]"
