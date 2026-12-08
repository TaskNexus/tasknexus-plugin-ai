"""清理 1.x 的模型组与 MCP 配置（含加密的 API Key）。

升级前请先备份：pg_dump -t projects_projectpluginconfig。本迁移不可逆，反向为 noop。
"""

from django.db import migrations

LEGACY_CONFIG_KEYS = ("model_groups", "mcp_servers")
LEGACY_SECRET_PREFIX = "model_group_api_key:"


def cleanup_legacy_ai_config(apps, schema_editor):
    ProjectPluginConfig = apps.get_model("projects", "ProjectPluginConfig")
    for record in ProjectPluginConfig.objects.filter(plugin_id="ai"):
        config = dict(record.config) if isinstance(record.config, dict) else {}
        secrets = dict(record.secrets) if isinstance(record.secrets, dict) else {}
        changed = False
        for key in LEGACY_CONFIG_KEYS:
            if key in config:
                config.pop(key)
                changed = True
        for key in [name for name in secrets if str(name).startswith(LEGACY_SECRET_PREFIX)]:
            secrets.pop(key)
            changed = True
        if changed:
            record.config = config
            record.secrets = secrets
            record.save(update_fields=["config", "secrets", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0004_refactor_agent_sessions"),
        ("projects", "0007_projectpluginconfig"),
    ]

    operations = [
        migrations.RunPython(cleanup_legacy_ai_config, migrations.RunPython.noop),
    ]
