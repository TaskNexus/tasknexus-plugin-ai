from __future__ import annotations

from typing import Any

from plugin_system.base import (
    PluginPermissionGroup,
    PluginUrlMount,
    TaskNexusPlugin,
)

from .config_schema import (
    AiProjectConfigHandler,
    McpServersService,
    ModelGroupsService,
)


class AiPlugin(TaskNexusPlugin):
    plugin_id = "ai"
    name = "AI 助手与模型管理"
    version = "1.0.0"

    def get_django_apps(self) -> list[str]:
        return ["tasknexus_ai.apps.TaskNexusAiConfig"]

    def get_url_mounts(self) -> list[PluginUrlMount]:
        return [
            PluginUrlMount(prefix="api/chat/", urlconf="tasknexus_ai.chat_urls"),
            PluginUrlMount(prefix="api/ai/", urlconf="tasknexus_ai.ai_urls"),
            PluginUrlMount(prefix="api/mcp/", urlconf="tasknexus_ai.mcp_urls"),
        ]

    def get_project_config_handler(self):
        return AiProjectConfigHandler()

    def get_permissions(self) -> dict[str, str]:
        return {"agent.chat": "REPORTER"}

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
                        "label_zh": "使用 AI 对话",
                        "label_en": "Use AI chat",
                    },
                ),
            ),
        ]

    def get_services(self) -> dict[str, Any]:
        return {
            "ai.model_groups": ModelGroupsService(),
            "ai.mcp_servers": McpServersService(),
        }
