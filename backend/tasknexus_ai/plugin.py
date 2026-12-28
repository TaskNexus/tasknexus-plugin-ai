from __future__ import annotations

from typing import Any

from plugin_system.base import (
    PluginCleanupProvider,
    PluginPeriodicTask,
    PluginPermissionGroup,
    PluginUrlMount,
    PluginWorkflowSpecDoc,
    TaskNexusPlugin,
)

# 本模块在宿主读取 settings 时就被导入（此时 Django apps 尚未就绪），
# 因此这里只能导入 plugin_system.base；其余模块一律在方法内延迟导入。
PLUGIN_ID = "ai"


class AiPlugin(TaskNexusPlugin):
    plugin_id = PLUGIN_ID
    name = "TaskNexus AI"
    version = "3.7.0"
    description = "通过 TaskNexus Agent 调度各平台 CLI Agent（由厂商插件提供），支持构建机账号管理、Agent 池调度、Web 对话、外部 PAT 接口与跨插件服务。"

    def get_django_apps(self) -> list[str]:
        return ["tasknexus_ai.apps.TaskNexusAiConfig"]

    def get_component_paths(self) -> list[str]:
        return ["tasknexus_ai.components"]

    def get_celery_imports(self) -> list[str]:
        return ["tasknexus_ai.tasks"]

    def get_url_mounts(self) -> list[PluginUrlMount]:
        return [
            PluginUrlMount(prefix="api/chat/", urlconf="tasknexus_ai.chat_urls"),
            PluginUrlMount(prefix="api/ai/", urlconf="tasknexus_ai.ai_urls"),
            PluginUrlMount(prefix="api/public/ai/", urlconf="tasknexus_ai.public_urls"),
            PluginUrlMount(prefix="api/stream/ai/", urlconf="tasknexus_ai.stream_urls"),
            PluginUrlMount(prefix="api/stream/public/ai/", urlconf="tasknexus_ai.public_stream_urls"),
        ]

    def get_periodic_tasks(self) -> list[PluginPeriodicTask]:
        return [
            PluginPeriodicTask(
                name="reap_orphan_runs",
                task="ai.reap_orphan_runs",
                schedule_seconds=30,
                description="回收心跳超时的 AI Agent 运行",
            ),
            PluginPeriodicTask(
                name="cleanup_old_events",
                task="ai.cleanup_old_events",
                schedule_seconds=3600,
                description="清理过期的 AI Agent 运行事件",
            ),
        ]

    def get_global_config_handler(self):
        from .config_schema import AiGlobalConfigHandler

        return AiGlobalConfigHandler()

    def get_project_config_handler(self):
        from .config_schema import AiProjectConfigHandler

        return AiProjectConfigHandler()

    def get_permissions(self) -> dict[str, str]:
        return {"agent.chat": "REPORTER", "agent.run": "DEVELOPER"}

    def get_permission_groups(self) -> list[PluginPermissionGroup]:
        return [
            PluginPermissionGroup(
                key="agent",
                label_zh="AI 助手",
                label_en="AI Assistant",
                permissions=(
                    {
                        "key": "agent.chat",
                        "default_role": "REPORTER",
                        "label_zh": "访问 AI 对话",
                        "label_en": "Access AI chat",
                    },
                    {
                        "key": "agent.run",
                        "default_role": "DEVELOPER",
                        "label_zh": "发起 AI Agent 运行",
                        "label_en": "Run AI agents",
                    },
                ),
            ),
        ]

    def get_workflow_spec_docs(self) -> list[PluginWorkflowSpecDoc]:
        return [
            PluginWorkflowSpecDoc(
                title="AI Agent Pipeline Components",
                order=35,
                markdown=(
                    "Components provided by the `ai` plugin:\n"
                    "- `ai_agent_run`: Execute a project AI Agent with optional `agent_id`, `model`, `execution_mode`, "
                    "`reasoning_effort`, `options`, dynamic `mcp_servers`, `enable_platform_mcp`, `run_in_workspace` "
                    "(runs local CLI in the active client-agent workspace using that agent's AI machine account; full CLI stream "
                    "output is also visible in client-agent task logs and defaults to `read_only`), "
                    "`autotest_device_id`, `interactive_mode` (`auto` / `on_decision` / `always`), "
                    "`human_wait_timeout_seconds` (max 300), and `timeout_action` (`approve_current` / `reject`), "
                    "returning `run_id`, `session_id`, `chat_url`, `interaction_state`, `decision_comment`, "
                    "`decision_source`, `turn_count`, `content`, `usage`, `native_session_id`, and `status`."
                ),
            )
        ]

    def get_cleanup_providers(self) -> list[PluginCleanupProvider]:
        from .cleanup import build_ai_cleanup_providers

        return build_ai_cleanup_providers()

    def on_task_deleted(self, task) -> None:
        from .cleanup import handle_task_deleted

        handle_task_deleted(task)

    def on_task_terminal(self, task, final_status: str) -> None:
        if final_status not in {"REVOKED", "FAILED"} or not getattr(task, "pipeline_id", ""):
            return
        from .models import AgentRun
        from .services.pipeline_sessions import pipeline_session_service
        from .services.runtime import runtime_service

        pipeline_session_service.cancel_for_pipeline(str(task.pipeline_id))
        if final_status != "REVOKED":
            return
        active_runs = list(
            AgentRun.objects.select_related("user").filter(
                source="pipeline",
                status__in=AgentRun.ACTIVE_STATUSES,
                caller_meta__pipeline_id=str(task.pipeline_id),
            )
        )
        for run in active_runs:
            runtime_service.cancel_run(user=run.user, run_id=run.id)

    def get_services(self) -> dict[str, Any]:
        from .components.collections.ai_agent import cleanup_pipeline_platform_token
        from .services import registry_service, runtime_service
        from .services.pipeline_sessions import pipeline_session_service

        return {
            "ai.agents": registry_service,
            "ai.runtime": runtime_service,
            "ai.pipeline_sessions": pipeline_session_service,
            "ai.run_cleanup.pipeline_platform_token": cleanup_pipeline_platform_token,
            "agent.module_provider.ai_runtime": AiRuntimeModuleProvider(),
        }


class AiRuntimeModuleProvider:
    DEFAULT_NODE_VERSION = "24.11.0"

    def get_module_specs(self, agent: dict[str, Any]) -> list[dict[str, Any]]:
        if "ai" not in (agent.get("features") or []):
            return []
        from .config_schema import get_execution_config

        version = str(get_execution_config().get("node_version") or "").strip()
        if not version:
            return []
        os_name = str(agent.get("os") or agent.get("platform") or "").strip().lower()
        bins = (
            {"node": "node.exe", "npm": "npm.cmd"}
            if os_name == "windows"
            else {"node": "bin/node", "npm": "bin/npm"}
        )
        return [
            {
                "id": "runtime.node",
                "kind": "tool",
                "version": version,
                "requires": [],
                "bins": bins,
                "entry": [],
                "check": ["node", "--version"],
            }
        ]

    def get_module_catalog(self) -> list[dict[str, Any]]:
        from .config_schema import get_execution_config

        version = str(get_execution_config().get("node_version") or "").strip()
        return [
            {
                "id": "runtime.node",
                "name": "Node.js 运行时",
                "kind": "tool",
                "source_type": "url",
                "default_version": version or self.DEFAULT_NODE_VERSION,
                "configured_version": version,
                "strip_components": 1,
                "urls_by_platform": {
                    "windows-x64": "https://nodejs.org/dist/v{version}/node-v{version}-win-x64.zip",
                    "linux-x64": "https://nodejs.org/dist/v{version}/node-v{version}-linux-x64.tar.gz",
                    "darwin-arm64": "https://nodejs.org/dist/v{version}/node-v{version}-darwin-arm64.tar.gz",
                },
                "bins": {"node": "bin/node"},
                "check": ["node", "--version"],
            }
        ]

    def set_module_version(self, module_id: str, version: str) -> str:
        if module_id != "runtime.node":
            raise ValueError(f"不支持更新模块：{module_id}")
        from django.db import transaction
        from plugin_system.models import PluginGlobalConfig

        from .config_schema import AiGlobalConfigHandler

        handler = AiGlobalConfigHandler()
        with transaction.atomic():
            record = PluginGlobalConfig.objects.select_for_update().filter(plugin_id=PLUGIN_ID).first()
            existing_config = dict(record.config) if record is not None else {}
            existing_secrets = dict(record.secrets) if record is not None else {}
            next_raw = dict(existing_config)
            execution = dict(next_raw.get("execution") or {})
            execution["node_version"] = version
            next_raw["execution"] = execution
            normalized, next_secrets = handler.validate_and_split(next_raw, existing_config, existing_secrets)
            record, _ = PluginGlobalConfig.objects.update_or_create(
                plugin_id=PLUGIN_ID,
                defaults={"config": normalized, "secrets": next_secrets},
            )
        handler.after_save(record.config)
        return record.config["execution"]["node_version"]
