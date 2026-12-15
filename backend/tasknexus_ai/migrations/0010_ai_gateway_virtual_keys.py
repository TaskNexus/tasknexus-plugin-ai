from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("chat", "0009_pipeline_node_session"),
    ]

    operations = [
        migrations.AlterField(
            model_name="agentrun",
            name="execution_target",
            field=models.CharField(default="runner", max_length=128),
        ),
        migrations.CreateModel(
            name="AiVirtualKey",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=128)),
                ("key_prefix", models.CharField(db_index=True, max_length=24)),
                ("key_hash", models.CharField(max_length=64, unique=True)),
                (
                    "key_type",
                    models.CharField(
                        choices=[("ephemeral", "临时租约"), ("user", "项目密钥")],
                        db_index=True,
                        default="user",
                        max_length=20,
                    ),
                ),
                ("project_id", models.IntegerField(db_index=True)),
                ("agent_id", models.CharField(blank=True, default="", max_length=64)),
                ("allowed_models", models.JSONField(blank=True, default=list)),
                ("rpm_limit", models.IntegerField(default=60)),
                ("max_total_tokens", models.BigIntegerField(blank=True, null=True)),
                ("used_total_tokens", models.BigIntegerField(default=0)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
                ("last_used_at", models.DateTimeField(blank=True, null=True)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ai_virtual_keys",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "chat_aivirtualkey",
                "ordering": ["-created_at", "-id"],
            },
        ),
        migrations.AddIndex(
            model_name="aivirtualkey",
            index=models.Index(
                fields=["project_id", "key_type", "revoked_at"],
                name="chat_aivk_proj_type_rev",
            ),
        ),
        migrations.CreateModel(
            name="AiGatewayUsageLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "auth_source",
                    models.CharField(
                        choices=[("virtual_key", "Virtual Key"), ("pat", "PAT")],
                        default="virtual_key",
                        max_length=20,
                    ),
                ),
                ("project_id", models.IntegerField(db_index=True)),
                ("agent_id", models.CharField(db_index=True, max_length=64)),
                ("provider", models.CharField(blank=True, default="", max_length=64)),
                ("model", models.CharField(blank=True, default="", max_length=255)),
                ("endpoint_path", models.CharField(blank=True, default="", max_length=255)),
                ("status_code", models.IntegerField(default=200)),
                ("input_tokens", models.BigIntegerField(default=0)),
                ("output_tokens", models.BigIntegerField(default=0)),
                ("cache_read_tokens", models.BigIntegerField(default=0)),
                ("total_tokens", models.BigIntegerField(default=0)),
                ("latency_ms", models.IntegerField(default=0)),
                ("is_stream", models.BooleanField(default=False)),
                ("error_message", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                (
                    "user",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="ai_gateway_usage_logs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "virtual_key",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="usage_logs",
                        to="chat.aivirtualkey",
                    ),
                ),
            ],
            options={
                "db_table": "chat_aigatewayusagelog",
                "ordering": ["-created_at", "-id"],
            },
        ),
        migrations.AddIndex(
            model_name="aigatewayusagelog",
            index=models.Index(
                fields=["project_id", "created_at"],
                name="chat_aigw_proj_created",
            ),
        ),
        migrations.AddIndex(
            model_name="aigatewayusagelog",
            index=models.Index(
                fields=["project_id", "agent_id", "created_at"],
                name="chat_aigw_proj_agent_at",
            ),
        ),
    ]
