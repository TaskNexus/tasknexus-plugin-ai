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


def serialize_session(session: ChatSession, *, active_run_id: int | None | bool = False) -> dict[str, Any]:
    if active_run_id is False:
        active_run_id = get_active_run_id(session)
    return {
        "id": session.id,
        "project_id": session.project_id,
        "agent_id": session.agent_id,
        "provider": session.provider,
        "title": session.title,
        "source": session.source,
        "model": session.model or "",
        "native_session_id": session.native_session_id,
        "working_dir": session.working_dir,
        "legacy": session.is_legacy,
        "active_run_id": active_run_id,
        "external_session_key": session.external_session_key,
        "knowledge_dataset_ids": list(session.knowledge_dataset_ids or []),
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
        "status": run.status,
        "cancel_requested": run.cancel_requested,
        "exit_code": run.exit_code,
        "error": run.error,
        "usage": run.usage or {},
        "last_seq": run.last_seq,
        "assistant_message_id": run.assistant_message_id,
        "caller_meta": run.caller_meta or {},
        "created_at": _dt(run.created_at),
        "started_at": _dt(run.started_at),
        "finished_at": _dt(run.finished_at),
    }
