from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0005_cleanup_legacy_ai_config"),
    ]

    operations = [
        migrations.AlterField(
            model_name="chatsession",
            name="source",
            field=models.CharField(
                choices=[
                    ("web", "Web"),
                    ("api", "API"),
                    ("service", "Service"),
                    ("pipeline", "Pipeline"),
                    ("autotest", "AutoTest"),
                    ("client_agent", "Client Agent"),
                ],
                default="web",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="agentrun",
            name="source",
            field=models.CharField(
                choices=[
                    ("web", "Web"),
                    ("api", "API"),
                    ("service", "Service"),
                    ("pipeline", "Pipeline"),
                    ("autotest", "AutoTest"),
                    ("client_agent", "Client Agent"),
                ],
                default="web",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="agentrun",
            name="caller_meta",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="agentrun",
            name="execution_target",
            field=models.CharField(default="runner", max_length=32),
        ),
        migrations.AddField(
            model_name="agentrun",
            name="runtime_secrets_encrypted",
            field=models.TextField(blank=True, default=""),
        ),
    ]
