from django.db import migrations, models


def mark_legacy_runner_sessions(apps, schema_editor):
    ChatSession = apps.get_model("chat", "ChatSession")
    AgentRun = apps.get_model("chat", "AgentRun")
    for session in ChatSession.objects.all().iterator():
        latest_target = (
            AgentRun.objects.filter(session_id=session.id)
            .order_by("-id")
            .values_list("execution_target", flat=True)
            .first()
        )
        if not session.agent_id:
            session.legacy = True
            session.save(update_fields=["legacy"])
            continue
        if not latest_target:
            session.legacy = True
            session.save(update_fields=["legacy"])
            continue
        if latest_target.startswith("client_agent:"):
            parts = latest_target.split(":", 2)
            if len(parts) == 3 and parts[1].strip().isdigit():
                session.client_agent_id = int(parts[1].strip())
                session.save(update_fields=["client_agent_id"])
                continue
        session.legacy = True
        session.save(update_fields=["legacy"])


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0010_ai_gateway_virtual_keys"),
    ]

    operations = [
        migrations.DeleteModel(name="AiGatewayUsageLog"),
        migrations.DeleteModel(name="AiVirtualKey"),
        migrations.AddField(
            model_name="chatsession",
            name="client_agent_id",
            field=models.IntegerField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="chatsession",
            name="legacy",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="agentrun",
            name="execution_target",
            field=models.CharField(blank=True, default="", max_length=128),
        ),
        migrations.CreateModel(
            name="AiMachineAccount",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("client_agent_id", models.IntegerField(db_index=True)),
                ("provider_key", models.CharField(db_index=True, max_length=64)),
                ("auth_mode", models.CharField(default="api_key", max_length=32)),
                ("credentials", models.JSONField(blank=True, default=dict)),
                ("secret_env_encrypted", models.TextField(blank=True, default="")),
                ("max_concurrency", models.IntegerField(default=2)),
                (
                    "egress",
                    models.CharField(
                        choices=[("direct", "直连"), ("vpn", "本机 VPN")],
                        default="direct",
                        max_length=16,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[("unknown", "未检测"), ("ready", "就绪"), ("error", "异常")],
                        default="unknown",
                        max_length=20,
                    ),
                ),
                ("cli_version", models.CharField(blank=True, default="", max_length=128)),
                ("checked_at", models.DateTimeField(blank=True, null=True)),
                ("error", models.TextField(blank=True, default="")),
                ("available_models", models.JSONField(blank=True, default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "chat_aimachineaccount",
                "ordering": ["client_agent_id", "provider_key"],
            },
        ),
        migrations.AddConstraint(
            model_name="aimachineaccount",
            constraint=models.UniqueConstraint(
                fields=("client_agent_id", "provider_key"),
                name="chat_aimachineaccount_agent_provider_unique",
            ),
        ),
        migrations.RunPython(mark_legacy_runner_sessions, migrations.RunPython.noop),
    ]
