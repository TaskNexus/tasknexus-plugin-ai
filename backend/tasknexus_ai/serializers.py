from __future__ import annotations

from typing import Any

from .models import AgentRun, ChatMessage, ChatSession


def _dt(value) -> str | None:
    return value.isoformat() if value else None


def serialize_message(message: ChatMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "role": message.role,
        "content": message.content,
        "metadata": message.metadata or {},
        "created_at": _dt(message.created_at),
    }


def get_active_run_id(session: ChatSession) -> int | None:
    return (
        AgentRun.objects.filter(session=session, status__in=AgentRun.ACTIVE_STATUSES)
        .order_by("-id")
        .values_list("id", flat=True)
        .first()
    )


def _public_caller_meta(caller_meta: Any) -> dict[str, Any]:
    if not isinstance(caller_meta, dict):
        return {}
    return {key: value for key, value in caller_meta.items() if not str(key).startswith("_")}


def serialize_session(session: ChatSession, *, active_run_id: int | None | bool = False) -> dict[str, Any]:
    if active_run_id is False:
        active_run_id = get_active_run_id(session)
    attachments = dict(session.context_attachments or {})
    if "knowledge" not in attachments and session.knowledge_dataset_ids:
        attachments["knowledge"] = {"dataset_ids": list(session.knowledge_dataset_ids)}
    kb_entry = attachments.get("knowledge")
    kb_ids = list(kb_entry.get("dataset_ids") or []) if isinstance(kb_entry, dict) else list(session.knowledge_dataset_ids or [])
    return {
        "id": session.id,
        "project_id": session.project_id,
        "agent_id": session.agent_id,
        "provider": session.provider,
        "client_agent_id": session.client_agent_id,
        "title": session.title,
        "source": session.source,
        "model": session.model or "",
        "native_session_id": session.native_session_id,
        "legacy": session.is_legacy,
        "active_run_id": active_run_id,
        "external_session_key": session.external_session_key,
        "context_attachments": attachments,
        "knowledge_dataset_ids": kb_ids,
        "created_at": _dt(session.created_at),
        "updated_at": _dt(session.updated_at),
    }


def serialize_sessions(sessions) -> list[dict[str, Any]]:
    sessions = list(sessions)
    active = dict(
        AgentRun.objects.filter(session__in=sessions, status__in=AgentRun.ACTIVE_STATUSES)
        .order_by("id")
        .values_list("session_id", "id")
    )
    return [serialize_session(session, active_run_id=active.get(session.id)) for session in sessions]


def serialize_run(run: AgentRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "session_id": run.session_id,
        "project_id": run.project_id,
        "agent_id": run.agent_id,
        "provider": run.provider,
        "model": run.model,
        "source": run.source,
        "quota_pool": run.quota_pool,
        "execution_target": run.execution_target,
        "options": dict(run.options or {}),
        "status": run.status,
        "cancel_requested": run.cancel_requested,
        "exit_code": run.exit_code,
        "error": run.error,
        "usage": run.usage or {},
        "last_seq": run.last_seq,
        "assistant_message_id": run.assistant_message_id,
        "caller_meta": _public_caller_meta(run.caller_meta),
        "created_at": _dt(run.created_at),
        "started_at": _dt(run.started_at),
        "finished_at": _dt(run.finished_at),
    }
