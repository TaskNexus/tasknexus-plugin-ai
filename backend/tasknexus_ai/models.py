from django.db import models
from django.db.models import Q
from users.models import User


class ChatSession(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="chat_sessions")
    project_id = models.IntegerField(null=True, blank=True)
    agent_id = models.CharField(max_length=64, blank=True, default="")
    provider = models.CharField(max_length=64, blank=True, default="")
    client_agent_id = models.IntegerField(null=True, blank=True, db_index=True)
    legacy = models.BooleanField(default=False)
    model = models.CharField(max_length=255, blank=True, null=True)
    native_session_id = models.CharField(max_length=255, blank=True, default="")
    working_dir = models.CharField(max_length=1024, blank=True, default="")
    home_dir = models.CharField(max_length=1024, blank=True, default="")
    external_session_key = models.CharField(max_length=255, blank=True, default="")
    knowledge_dataset_ids = models.JSONField(default=list, blank=True)
    context_attachments = models.JSONField(default=dict, blank=True)
    source = models.CharField(max_length=32, default="web")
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
        return bool(self.legacy or not self.agent_id)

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
    source = models.CharField(max_length=32, default="web")
    quota_pool = models.CharField(max_length=20, default="user", db_index=True)
    options = models.JSONField(default=dict, blank=True)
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
    execution_target = models.CharField(max_length=128, blank=True, default="")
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


class PipelineNodeSession(models.Model):
    STATE_RUNNING = "RUNNING"
    STATE_WAITING_HUMAN = "WAITING_HUMAN"
    STATE_APPROVED = "APPROVED"
    STATE_REJECTED = "REJECTED"
    STATE_COMPLETED = "COMPLETED"
    STATE_FAILED = "FAILED"
    STATE_CANCELLED = "CANCELLED"
    STATE_CHOICES = [
        (STATE_RUNNING, "运行中"),
        (STATE_WAITING_HUMAN, "等待人工确认"),
        (STATE_APPROVED, "已通过"),
        (STATE_REJECTED, "已驳回"),
        (STATE_COMPLETED, "已完成"),
        (STATE_FAILED, "已失败"),
        (STATE_CANCELLED, "已取消"),
    ]
    ACTIVE_STATES = (STATE_RUNNING, STATE_WAITING_HUMAN)
    TERMINAL_STATES = (
        STATE_APPROVED,
        STATE_REJECTED,
        STATE_COMPLETED,
        STATE_FAILED,
        STATE_CANCELLED,
    )

    MODE_AUTO = "auto"
    MODE_ON_DECISION = "on_decision"
    MODE_ALWAYS = "always"
    MODE_CHOICES = [
        (MODE_AUTO, "全自动"),
        (MODE_ON_DECISION, "按需人工确认"),
        (MODE_ALWAYS, "总是人工确认"),
    ]

    TIMEOUT_APPROVE_CURRENT = "approve_current"
    TIMEOUT_REJECT = "reject"
    TIMEOUT_ACTION_CHOICES = [
        (TIMEOUT_APPROVE_CURRENT, "超时自动通过"),
        (TIMEOUT_REJECT, "超时驳回"),
    ]

    DECISION_SOURCE_HUMAN = "human"
    DECISION_SOURCE_TIMEOUT = "timeout"

    project_id = models.IntegerField(db_index=True)
    task_id = models.IntegerField(db_index=True)
    root_pipeline_id = models.CharField(max_length=128, db_index=True)
    backend_node_id = models.CharField(max_length=128, db_index=True)
    frontend_node_id = models.CharField(max_length=128, blank=True, default="")
    node_name = models.CharField(max_length=255, blank=True, default="")
    session = models.OneToOneField(
        ChatSession,
        on_delete=models.CASCADE,
        related_name="pipeline_node_session",
    )
    current_run = models.ForeignKey(
        AgentRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    state = models.CharField(
        max_length=32,
        choices=STATE_CHOICES,
        default=STATE_RUNNING,
        db_index=True,
    )
    interactive_mode = models.CharField(
        max_length=32,
        choices=MODE_CHOICES,
        default=MODE_AUTO,
    )
    turn_count = models.IntegerField(default=1)
    human_wait_timeout_seconds = models.IntegerField(default=300)
    wait_deadline = models.DateTimeField(null=True, blank=True)
    timeout_action = models.CharField(
        max_length=32,
        choices=TIMEOUT_ACTION_CHOICES,
        default=TIMEOUT_APPROVE_CURRENT,
    )
    decision_summary = models.TextField(blank=True, default="")
    decision_comment = models.TextField(blank=True, default="")
    decided_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_source = models.CharField(max_length=32, blank=True, default="")
    node_runtime_encrypted = models.TextField(blank=True, default="")
    cleanup_handlers = models.JSONField(default=list, blank=True)
    capabilities = models.JSONField(default=list, blank=True)
    execution_mode = models.CharField(max_length=32, blank=True, default="")
    reasoning_effort = models.CharField(max_length=32, blank=True, default="")
    timeout_seconds = models.IntegerField(null=True, blank=True)
    cleaned_up = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_pipelinenodesession"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["root_pipeline_id", "backend_node_id"],
                name="chat_pns_pipeline_node",
            ),
            models.Index(
                fields=["task_id", "state"],
                name="chat_pns_task_state",
            ),
        ]

    def __str__(self):
        return f"pipeline session {self.session_id} ({self.state})"


class AiMachineAccount(models.Model):
    EGRESS_DIRECT = "direct"
    EGRESS_VPN = "vpn"
    EGRESS_CHOICES = [
        (EGRESS_DIRECT, "直连"),
        (EGRESS_VPN, "本机 VPN"),
    ]

    STATUS_UNKNOWN = "unknown"
    STATUS_READY = "ready"
    STATUS_ERROR = "error"
    STATUS_CHOICES = [
        (STATUS_UNKNOWN, "未检测"),
        (STATUS_READY, "就绪"),
        (STATUS_ERROR, "异常"),
    ]

    client_agent_id = models.IntegerField(db_index=True)
    provider_key = models.CharField(max_length=64, db_index=True)
    auth_mode = models.CharField(max_length=32, default="api_key")
    credentials = models.JSONField(default=dict, blank=True)
    secret_env_encrypted = models.TextField(blank=True, default="")
    max_concurrency = models.IntegerField(default=2)
    egress = models.CharField(max_length=16, choices=EGRESS_CHOICES, default=EGRESS_DIRECT)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_UNKNOWN)
    cli_version = models.CharField(max_length=128, blank=True, default="")
    checked_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")
    available_models = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_aimachineaccount"
        ordering = ["client_agent_id", "provider_key"]
        constraints = [
            models.UniqueConstraint(
                fields=["client_agent_id", "provider_key"],
                name="chat_aimachineaccount_agent_provider_unique",
            ),
        ]

    def __str__(self):
        return f"agent {self.client_agent_id} / {self.provider_key} ({self.auth_mode})"
