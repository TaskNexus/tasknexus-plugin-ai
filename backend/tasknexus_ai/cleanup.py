from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce

from plugin_system.base import PluginCleanupProvider, PluginCleanupResult
from time_utils.utils import now

from .models import AgentRun, ChatSession, PipelineNodeSession


def _iter_chunks(items: list[int], chunk_size: int):
    step = max(1, chunk_size)
    for start in range(0, len(items), step):
        yield items[start : start + step]


def handle_task_deleted(task) -> int:
    conditions = Q(task_id=task.id)
    pipeline_id = str(getattr(task, "pipeline_id", "") or "").strip()
    if pipeline_id:
        conditions |= Q(root_pipeline_id=pipeline_id)
    node_sessions = list(
        PipelineNodeSession.objects.select_related("session")
        .filter(conditions)
        .exclude(state__in=PipelineNodeSession.ACTIVE_STATES)
    )
    if not node_sessions:
        return 0
    node_session_ids = [item.id for item in node_sessions]
    pipeline_chat_session_ids = [
        item.session_id
        for item in node_sessions
        if item.session and item.session.source == "pipeline"
    ]
    with transaction.atomic():
        PipelineNodeSession.objects.filter(id__in=node_session_ids).delete()
        if pipeline_chat_session_ids:
            ChatSession.objects.filter(
                id__in=pipeline_chat_session_ids,
                source="pipeline",
            ).delete()
    return len(node_session_ids)


def _agent_run_queryset(retention_days: int):
    cutoff = now() - timedelta(days=retention_days)
    return AgentRun.objects.annotate(
        effective_time=Coalesce("finished_at", "created_at")
    ).filter(
        status__in=AgentRun.TERMINAL_STATUSES,
        effective_time__lt=cutoff,
    )


def _protected_agent_run_ids() -> set[int]:
    return set(
        PipelineNodeSession.objects.filter(
            state__in=PipelineNodeSession.ACTIVE_STATES,
            current_run_id__isnull=False,
        ).values_list("current_run_id", flat=True)
    )


def preview_agent_runs(
    retention_days: int,
    keep_min: int,
    max_items: int,
) -> PluginCleanupResult:
    queryset = _agent_run_queryset(retention_days)
    protected_ids = _protected_agent_run_ids()
    skipped_count = queryset.filter(id__in=protected_ids).count()
    candidate_ids = list(
        queryset.exclude(id__in=protected_ids)
        .order_by("effective_time", "id")
        .values_list("id", flat=True)[:max_items]
    )
    return PluginCleanupResult(
        deleted_count=len(candidate_ids),
        freed_bytes=0,
        skipped_count=skipped_count,
    )


def execute_agent_runs(
    retention_days: int,
    keep_min: int,
    batch_size: int,
    max_items: int,
) -> PluginCleanupResult:
    queryset = _agent_run_queryset(retention_days)
    protected_ids = _protected_agent_run_ids()
    skipped_count = queryset.filter(id__in=protected_ids).count()
    candidate_ids = list(
        queryset.exclude(id__in=protected_ids)
        .order_by("effective_time", "id")
        .values_list("id", flat=True)[:max_items]
    )
    deleted_count = 0
    for chunk in _iter_chunks(candidate_ids, batch_size):
        with transaction.atomic():
            AgentRun.objects.filter(id__in=chunk).delete()
        deleted_count += len(chunk)
    return PluginCleanupResult(
        deleted_count=deleted_count,
        freed_bytes=0,
        skipped_count=skipped_count,
    )


def _protected_chat_session_ids() -> set[int]:
    active_run_sessions = set(
        AgentRun.objects.filter(status__in=AgentRun.ACTIVE_STATUSES).values_list(
            "session_id", flat=True
        )
    )
    active_node_sessions = set(
        PipelineNodeSession.objects.filter(
            state__in=PipelineNodeSession.ACTIVE_STATES
        ).values_list("session_id", flat=True)
    )
    return active_run_sessions | active_node_sessions


def preview_chat_sessions(
    retention_days: int,
    keep_min: int,
    max_items: int,
) -> PluginCleanupResult:
    cutoff = now() - timedelta(days=retention_days)
    queryset = ChatSession.objects.filter(updated_at__lt=cutoff)
    protected_ids = _protected_chat_session_ids()
    skipped_count = queryset.filter(id__in=protected_ids).count()
    candidate_ids = list(
        queryset.exclude(id__in=protected_ids)
        .order_by("updated_at", "id")
        .values_list("id", flat=True)[:max_items]
    )
    return PluginCleanupResult(
        deleted_count=len(candidate_ids),
        freed_bytes=0,
        skipped_count=skipped_count,
    )


def execute_chat_sessions(
    retention_days: int,
    keep_min: int,
    batch_size: int,
    max_items: int,
) -> PluginCleanupResult:
    cutoff = now() - timedelta(days=retention_days)
    queryset = ChatSession.objects.filter(updated_at__lt=cutoff)
    protected_ids = _protected_chat_session_ids()
    skipped_count = queryset.filter(id__in=protected_ids).count()
    candidate_ids = list(
        queryset.exclude(id__in=protected_ids)
        .order_by("updated_at", "id")
        .values_list("id", flat=True)[:max_items]
    )
    deleted_count = 0
    for chunk in _iter_chunks(candidate_ids, batch_size):
        with transaction.atomic():
            ChatSession.objects.filter(id__in=chunk).delete()
        deleted_count += len(chunk)
    return PluginCleanupResult(
        deleted_count=deleted_count,
        freed_bytes=0,
        skipped_count=skipped_count,
    )


def build_ai_cleanup_providers() -> list[PluginCleanupProvider]:
    return [
        PluginCleanupProvider(
            key="agent_runs",
            name_zh="历史 AI Agent 运行与事件流",
            name_en="Historical AI Agent Runs & Events",
            description_zh="清理超过保留天数的终态 AgentRun 及其关联事件流，释放数据库存储空间。",
            description_en="Delete terminal AgentRun records and cascaded AgentRunEvent streams past retention.",
            preview=preview_agent_runs,
            execute=execute_agent_runs,
            default_enabled=True,
            default_retention_days=60,
            min_retention_days=7,
            max_retention_days=3650,
            supports_keep_min=False,
            guard_note_zh="排队中、运行中以及关联活跃工作流人工确认节点的 AI 运行绝不会被清理。",
            guard_note_en="Queued, running, and active pipeline-node AgentRuns are never deleted.",
        ),
        PluginCleanupProvider(
            key="chat_sessions",
            name_zh="过期 AI 对话会话",
            name_en="Stale AI Chat Sessions",
            description_zh="默认关闭；开启后清理长期未更新的历史对话会话及消息记录。",
            description_en="Disabled by default; deletes inactive chat sessions and messages past retention.",
            preview=preview_chat_sessions,
            execute=execute_chat_sessions,
            default_enabled=False,
            default_retention_days=180,
            min_retention_days=14,
            max_retention_days=3650,
            supports_keep_min=False,
            guard_note_zh="包含活跃运行或关联活跃工作流节点的会话绝不会被清理。",
            guard_note_en="Sessions with active runs or active pipeline nodes are never deleted.",
        ),
    ]
