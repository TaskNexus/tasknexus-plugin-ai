from django.db import models
from django.db.models import Q
from users.models import User


class ChatSession(models.Model):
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
    execution_target = models.CharField(max_length=128, default="runner")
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


class AiVirtualKey(models.Model):
    KEY_TYPE_EPHEMERAL = "ephemeral"
    KEY_TYPE_USER = "user"
    KEY_TYPE_CHOICES = [
        (KEY_TYPE_EPHEMERAL, "临时租约"),
        (KEY_TYPE_USER, "项目密钥"),
    ]

    name = models.CharField(max_length=128)
    key_prefix = models.CharField(max_length=24, db_index=True)
    key_hash = models.CharField(max_length=64, unique=True)
    key_type = models.CharField(
        max_length=20,
        choices=KEY_TYPE_CHOICES,
        default=KEY_TYPE_USER,
        db_index=True,
    )
    project_id = models.IntegerField(db_index=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="ai_virtual_keys")
    agent_id = models.CharField(max_length=64, blank=True, default="")
    allowed_models = models.JSONField(default=list, blank=True)
    rpm_limit = models.IntegerField(default=60)
    max_total_tokens = models.BigIntegerField(null=True, blank=True)
    used_total_tokens = models.BigIntegerField(default=0)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_aivirtualkey"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["project_id", "key_type", "revoked_at"],
                name="chat_aivk_proj_type_rev",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.key_prefix})"


class AiGatewayUsageLog(models.Model):
    AUTH_SOURCE_VIRTUAL_KEY = "virtual_key"
    AUTH_SOURCE_PAT = "pat"
    AUTH_SOURCE_CHOICES = [
        (AUTH_SOURCE_VIRTUAL_KEY, "Virtual Key"),
        (AUTH_SOURCE_PAT, "PAT"),
    ]

    virtual_key = models.ForeignKey(
        AiVirtualKey,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="usage_logs",
    )
    auth_source = models.CharField(
        max_length=20,
        choices=AUTH_SOURCE_CHOICES,
        default=AUTH_SOURCE_VIRTUAL_KEY,
    )
    project_id = models.IntegerField(db_index=True)
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ai_gateway_usage_logs",
    )
    agent_id = models.CharField(max_length=64, db_index=True)
    provider = models.CharField(max_length=64, blank=True, default="")
    model = models.CharField(max_length=255, blank=True, default="")
    endpoint_path = models.CharField(max_length=255, blank=True, default="")
    status_code = models.IntegerField(default=200)
    input_tokens = models.BigIntegerField(default=0)
    output_tokens = models.BigIntegerField(default=0)
    cache_read_tokens = models.BigIntegerField(default=0)
    total_tokens = models.BigIntegerField(default=0)
    latency_ms = models.IntegerField(default=0)
    is_stream = models.BooleanField(default=False)
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        app_label = "chat"
        db_table = "chat_aigatewayusagelog"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["project_id", "created_at"],
                name="chat_aigw_proj_created",
            ),
            models.Index(
                fields=["project_id", "agent_id", "created_at"],
                name="chat_aigw_proj_agent_at",
            ),
        ]

    def __str__(self):
        return f"gateway usage {self.project_id}/{self.agent_id} ({self.status_code})"
