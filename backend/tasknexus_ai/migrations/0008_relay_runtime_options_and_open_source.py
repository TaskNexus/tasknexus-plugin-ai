from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("chat", "0007_chatsession_knowledge_dataset_ids"),
    ]

    operations = [
        migrations.AddField(
            model_name="chatsession",
            name="context_attachments",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AlterField(
            model_name="chatsession",
            name="source",
            field=models.CharField(default="web", max_length=32),
        ),
        migrations.AddField(
            model_name="agentrun",
            name="options",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="agentrun",
            name="quota_pool",
            field=models.CharField(db_index=True, default="user", max_length=20),
        ),
        migrations.AlterField(
            model_name="agentrun",
            name="source",
            field=models.CharField(default="web", max_length=32),
        ),
    ]
