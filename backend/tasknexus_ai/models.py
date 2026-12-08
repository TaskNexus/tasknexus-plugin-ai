from django.db import models
from django.db.models import Q
from users.models import User


class ChatSession(models.Model):
    SOURCE_CHOICES = [
        ("web", "Web"),
        ("api", "API"),
        ("service", "Service"),
        ("pipeline", "Pipeline"),
        ("autotest", "AutoTest"),
        ("client_agent", "Client Agent"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="chat_sessions")
    project_id = models.IntegerField(null=True, blank=True)
    agent_id = models.CharField(max_length=64, blank=True, default="")
    provider = models.CharField(max_length=64, blank=True, default="")
    model = models.CharField(max_length=255, blank=True, null=True)
    native_session_id = models.CharField(max_length=255, blank=True, default="")
    working_dir = models.CharField(max_length=1024, blank=True, default="")
    home_dir = models.CharField(max_length=1024, blank=True, default="")
    external_session_key = models.CharField(max_length=255, blank=True, default="")
    knowledge_dataset_ids = models.JSONField(default=list, blank=True)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default="web")
    title = models.CharField(max_length=255, default="New Chat")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_chatsession"
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "project_id", "agent_id", "external_session_key"],
                condition=~Q(external_session_key=""),
                name="chat_session_external_key_unique",
            ),
        ]

    @property
    def is_legacy(self) -> bool:
        return not self.agent_id

    def __str__(self):
        return f"{self.user.username} - {self.title}"


class ChatMessage(models.Model):
    ROLE_CHOICES = [
        ("user", "User"),
        ("assistant", "Assistant"),
        ("system", "System"),
        ("tool", "Tool"),
        ("error", "Error"),
    ]

    session = models.ForeignKey(ChatSession, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    content = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_chatmessage"
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.session.id} - {self.role}: {self.content[:50]}"


class AgentRun(models.Model):
    STATUS_QUEUED = "queued"
    STATUS_RUNNING = "running"
    STATUS_SUCCEEDED = "succeeded"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_TIMEOUT = "timeout"
    STATUS_CHOICES = [
        (STATUS_QUEUED, "Queued"),
        (STATUS_RUNNING, "Running"),
        (STATUS_SUCCEEDED, "Succeeded"),
        (STATUS_FAILED, "Failed"),
        (STATUS_CANCELLED, "Cancelled"),
        (STATUS_TIMEOUT, "Timeout"),
    ]
    ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING)
    TERMINAL_STATUSES = (STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED, STATUS_TIMEOUT)

    session = models.ForeignKey(ChatSession, on_delete=models.CASCADE, related_name="runs")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="agent_runs")
    project_id = models.IntegerField()
    agent_id = models.CharField(max_length=64)
    provider = models.CharField(max_length=64)
    model = models.CharField(max_length=255, blank=True, default="")
    source = models.CharField(max_length=20, choices=ChatSession.SOURCE_CHOICES, default="web")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED, db_index=True)
    cancel_requested = models.BooleanField(default=False)
    exit_code = models.IntegerField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    usage = models.JSONField(default=dict, blank=True)
    last_seq = models.IntegerField(default=0)
    user_message = models.ForeignKey(
        ChatMessage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    assistant_message = models.ForeignKey(
        ChatMessage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    caller_meta = models.JSONField(default=dict, blank=True)
    execution_target = models.CharField(max_length=32, default="runner")
    runtime_secrets_encrypted = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_agentrun"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "heartbeat_at"], name="chat_agentrun_status_hb"),
            models.Index(fields=["session", "status"], name="chat_agentrun_session_status"),
        ]

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES

    def __str__(self):
        return f"run {self.id} ({self.agent_id}, {self.status})"


class AgentRunEvent(models.Model):
    run = models.ForeignKey(AgentRun, on_delete=models.CASCADE, related_name="events")
    seq = models.IntegerField()
    type = models.CharField(max_length=32)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_agentrunevent"
        ordering = ["seq"]
        constraints = [
            models.UniqueConstraint(fields=["run", "seq"], name="chat_agentrunevent_run_seq_unique"),
        ]
