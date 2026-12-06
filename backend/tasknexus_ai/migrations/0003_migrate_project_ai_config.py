from django.db import migrations


def migrate_project_ai_config(apps, schema_editor):
    from plugin_system.crypto import encrypt_secret

    Project = apps.get_model("projects", "Project")
    ProjectPluginConfig = apps.get_model("projects", "ProjectPluginConfig")

    for project in Project.objects.all():
        extra_config = project.extra_config if isinstance(project.extra_config, dict) else {}
        raw_groups = extra_config.get("model_groups")
        raw_servers = extra_config.get("mcp_servers")
        if not raw_groups and not raw_servers:
            continue
        if ProjectPluginConfig.objects.filter(project_id=project.id, plugin_id="ai").exists():
            continue

        normalized_groups = []
        secrets = {}
        if isinstance(raw_groups, list):
            for group in raw_groups:
                if not isinstance(group, dict):
                    continue
                title = str(group.get("title") or "").strip()
                if not title:
                    continue
                api_key = str(group.get("api_key") or "").strip()
                if api_key:
                    secrets[f"model_group_api_key:{title}"] = encrypt_secret(api_key)
                normalized_groups.append(
                    {
                        "title": title,
                        "enabled": bool(group.get("enabled", True)),
                        "protocol": str(group.get("protocol") or "").strip()
                        or ("openai_compatible" if str(group.get("api_url") or "").strip() else "google"),
                        "api_url": str(group.get("api_url") or "").strip(),
                        "models": group.get("models") if isinstance(group.get("models"), list) else [],
                    }
                )

        normalized_servers = []
        if isinstance(raw_servers, list):
            for server in raw_servers:
                if not isinstance(server, dict):
                    continue
                normalized_servers.append(
                    {
                        "id": str(server.get("id") or "").strip(),
                        "name": str(server.get("name") or server.get("id") or "").strip(),
                        "url": str(server.get("url") or "").strip(),
                        "enabled": bool(server.get("enabled", True)),
                        "description": str(server.get("description") or "").strip(),
                    }
                )

        ProjectPluginConfig.objects.create(
            project_id=project.id,
            plugin_id="ai",
            config={
                "model_groups": normalized_groups,
                "mcp_servers": normalized_servers,
            },
            secrets=secrets,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0002_chatsession_source"),
        ("projects", "0007_projectpluginconfig"),
    ]

    operations = [
        migrations.RunPython(migrate_project_ai_config, migrations.RunPython.noop),
    ]
