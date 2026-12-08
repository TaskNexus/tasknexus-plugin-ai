import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import Q


SOURCE_CHOICES = [("web", "Web"), ("api", "API"), ("service", "Service"), ("pipeline", "Pipeline")]


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("chat", "0003_migrate_project_ai_config"),
    ]

    operations = [
        migrations.RemoveField(model_name="chatsession", name="model_group"),
        migrations.RemoveField(model_name="chatsession", name="summary"),
        migrations.RemoveField(model_name="chatsession", name="last_summarized_message_id"),
        migrations.AddField(
            model_name="chatsession",
            name="agent_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="chatsession",
            name="provider",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="chatsession",
            name="native_session_id",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="chatsession",
            name="working_dir",
            field=models.CharField(blank=True, default="", max_length=1024),
        ),
        migrations.AddField(
            model_name="chatsession",
            name="home_dir",
            field=models.CharField(blank=True, default="", max_length=1024),
        ),
        migrations.AddField(
            model_name="chatsession",
            name="external_session_key",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AlterField(
            model_name="chatsession",
            name="source",
            field=models.CharField(choices=SOURCE_CHOICES, default="web", max_length=20),
        ),
        migrations.AddConstraint(
            model_name="chatsession",
            constraint=models.UniqueConstraint(
                condition=~Q(external_session_key=""),
                fields=("user", "project_id", "agent_id", "external_session_key"),
                name="chat_session_external_key_unique",
            ),
        ),
        migrations.AlterModelOptions(
            name="chatmessage",
            options={"ordering": ["created_at", "id"]},
        ),
        migrations.AlterField(
            model_name="chatmessage",
            name="role",
            field=models.CharField(
                choices=[
                    ("user", "User"),
                    ("assistant", "Assistant"),
                    ("system", "System"),
                    ("tool", "Tool"),
                    ("error", "Error"),
                ],
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="chatmessage",
            name="metadata",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.CreateModel(
            name="AgentRun",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("project_id", models.IntegerField()),
                ("agent_id", models.CharField(max_length=64)),
                ("provider", models.CharField(max_length=64)),
                ("model", models.CharField(blank=True, default="", max_length=255)),
                ("source", models.CharField(choices=SOURCE_CHOICES, default="web", max_length=20)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("queued", "Queued"),
                            ("running", "Running"),
                            ("succeeded", "Succeeded"),
                            ("failed", "Failed"),
                            ("cancelled", "Cancelled"),
                            ("timeout", "Timeout"),
                        ],
                        db_index=True,
                        default="queued",
                        max_length=20,
                    ),
                ),
                ("cancel_requested", models.BooleanField(default=False)),
                ("exit_code", models.IntegerField(blank=True, null=True)),
                ("error", models.TextField(blank=True, default="")),
                ("usage", models.JSONField(blank=True, default=dict)),
                ("last_seq", models.IntegerField(default=0)),
                ("heartbeat_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                (
                    "user_message",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="chat.chatmessage",
                    ),
                ),
                (
                    "assistant_message",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="chat.chatmessage",
                    ),
                ),
                (
                    "session",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="runs",
                        to="chat.chatsession",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agent_runs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "chat_agentrun",
                "ordering": ["-created_at", "-id"],
                "indexes": [
                    models.Index(fields=["status", "heartbeat_at"], name="chat_agentrun_status_hb"),
                    models.Index(fields=["session", "status"], name="chat_agentrun_session_status"),
                ],
            },
        ),
        migrations.CreateModel(
            name="AgentRunEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("seq", models.IntegerField()),
                ("type", models.CharField(max_length=32)),
                ("payload", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="events",
                        to="chat.agentrun",
                    ),
                ),
            ],
            options={
                "db_table": "chat_agentrunevent",
                "ordering": ["seq"],
                "constraints": [
                    models.UniqueConstraint(fields=("run", "seq"), name="chat_agentrunevent_run_seq_unique"),
                ],
            },
        ),
    ]
