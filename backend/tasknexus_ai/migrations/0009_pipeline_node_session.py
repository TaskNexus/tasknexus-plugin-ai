from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("chat", "0008_relay_runtime_options_and_open_source"),
    ]

    operations = [
        migrations.CreateModel(
            name="PipelineNodeSession",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("project_id", models.IntegerField(db_index=True)),
                ("task_id", models.IntegerField(db_index=True)),
                ("root_pipeline_id", models.CharField(db_index=True, max_length=128)),
                ("backend_node_id", models.CharField(db_index=True, max_length=128)),
                ("frontend_node_id", models.CharField(blank=True, default="", max_length=128)),
                ("node_name", models.CharField(blank=True, default="", max_length=255)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("RUNNING", "运行中"),
                            ("WAITING_HUMAN", "等待人工确认"),
                            ("APPROVED", "已通过"),
                            ("REJECTED", "已驳回"),
                            ("COMPLETED", "已完成"),
                            ("FAILED", "已失败"),
                            ("CANCELLED", "已取消"),
                        ],
                        db_index=True,
                        default="RUNNING",
                        max_length=32,
                    ),
                ),
                (
                    "interactive_mode",
                    models.CharField(
                        choices=[
                            ("auto", "全自动"),
                            ("on_decision", "按需人工确认"),
                            ("always", "总是人工确认"),
                        ],
                        default="auto",
                        max_length=32,
                    ),
                ),
                ("turn_count", models.IntegerField(default=1)),
                ("human_wait_timeout_seconds", models.IntegerField(default=300)),
                ("wait_deadline", models.DateTimeField(blank=True, null=True)),
                (
                    "timeout_action",
                    models.CharField(
                        choices=[
                            ("approve_current", "超时自动通过"),
                            ("reject", "超时驳回"),
                        ],
                        default="approve_current",
                        max_length=32,
                    ),
                ),
                ("decision_summary", models.TextField(blank=True, default="")),
                ("decision_comment", models.TextField(blank=True, default="")),
                ("decided_at", models.DateTimeField(blank=True, null=True)),
                ("decision_source", models.CharField(blank=True, default="", max_length=32)),
                ("node_runtime_encrypted", models.TextField(blank=True, default="")),
                ("cleanup_handlers", models.JSONField(blank=True, default=list)),
                ("capabilities", models.JSONField(blank=True, default=list)),
                ("execution_mode", models.CharField(blank=True, default="", max_length=32)),
                ("reasoning_effort", models.CharField(blank=True, default="", max_length=32)),
                ("timeout_seconds", models.IntegerField(blank=True, null=True)),
                ("cleaned_up", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "current_run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="chat.agentrun",
                    ),
                ),
                (
                    "decided_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "session",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="pipeline_node_session",
                        to="chat.chatsession",
                    ),
                ),
            ],
            options={
                "db_table": "chat_pipelinenodesession",
                "ordering": ["-created_at", "-id"],
            },
        ),
        migrations.AddIndex(
            model_name="pipelinenodesession",
            index=models.Index(
                fields=["root_pipeline_id", "backend_node_id"],
                name="chat_pns_pipeline_node",
            ),
        ),
        migrations.AddIndex(
            model_name="pipelinenodesession",
            index=models.Index(
                fields=["task_id", "state"],
                name="chat_pns_task_state",
            ),
        ),
    ]
