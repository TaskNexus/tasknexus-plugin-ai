from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone
from plugin_system.crypto import decrypt_secret
from rest_framework.exceptions import PermissionDenied
from tasks.models import TaskInstance

from ..config_schema import AgentConfigError, resolve_project_agent
from ..models import AgentRun, ChatMessage, PipelineNodeSession
from ..serializers import serialize_message, serialize_run, serialize_session
from .runtime import (
    AgentRunError,
    _check_permission,
    _get_project,
    can_chat,
    cleanup_run_resources,
    runtime_service,
)

MAX_HUMAN_WAIT_SECONDS = 300
DEFAULT_HUMAN_WAIT_SECONDS = 300
FENCED_JSON_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def extract_decision_signal(content: str) -> tuple[bool, bool, str]:
    raw = str(content or "").strip()
    if not raw:
        return False, False, ""
    candidates: list[str] = [raw]
    for match in FENCED_JSON_RE.finditer(raw):
        block = match.group(1).strip()
        if block:
            candidates.append(block)
    brace_start = raw.find("{")
    brace_end = raw.rfind("}")
    if brace_start >= 0 and brace_end > brace_start:
        candidates.append(raw[brace_start : brace_end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            needs = parsed.get("needs_human_decision") is True
            summary = str(parsed.get("decision_summary") or parsed.get("summary") or "").strip()
            return True, needs, summary
    return False, False, ""


def cleanup_pipeline_node_session(node_session: PipelineNodeSession) -> None:
    updated = PipelineNodeSession.objects.filter(
        id=node_session.id,
        cleaned_up=False,
    ).update(
        cleaned_up=True,
        node_runtime_encrypted="",
        updated_at=timezone.now(),
    )
    if not updated:
        return
    handlers = list(node_session.cleanup_handlers or [])
    if handlers:
        cleanup_run_resources({"_cleanup_handlers": handlers}, force=True)
    node_session.cleaned_up = True
    node_session.node_runtime_encrypted = ""


def resolve_latest_assistant_content(node_session: PipelineNodeSession) -> str:
    if (
        node_session.current_run is not None
        and node_session.current_run.assistant_message is not None
        and node_session.current_run.assistant_message.role == "assistant"
        and (node_session.current_run.assistant_message.content or "").strip()
    ):
        return node_session.current_run.assistant_message.content
    latest = (
        ChatMessage.objects.filter(session_id=node_session.session_id, role="assistant")
        .order_by("-id")
        .first()
    )
    return latest.content if latest else ""


def _user_display(user) -> dict[str, Any] | None:
    if user is None:
        return None
    full_name = (getattr(user, "get_full_name", lambda: "")() or "").strip()
    return {
        "id": user.id,
        "username": user.username,
        "display_name": full_name or user.username,
    }


def _can_run(user, project) -> bool:
    try:
        _check_permission(user, project, "agent.run")
        return True
    except AgentRunError:
        return False


class PipelineSessionService:
    def get_node_interaction(self, task, backend_node_id: str) -> dict[str, Any] | None:
        pipeline_id = str(getattr(task, "pipeline_id", "") or "").strip()
        if not pipeline_id or not backend_node_id:
            return None
        node_session = (
            PipelineNodeSession.objects.filter(
                root_pipeline_id=pipeline_id,
                backend_node_id=str(backend_node_id),
            )
            .order_by("-id")
            .first()
        )
        if node_session is None:
            return None
        return self._serialize_interaction_brief(node_session)

    def get_session_interaction(self, session_id: int) -> dict[str, Any] | None:
        node_session = (
            PipelineNodeSession.objects.filter(session_id=int(session_id))
            .order_by("-id")
            .first()
        )
        if node_session is None:
            return None
        return self._serialize_interaction_brief(node_session)

    def get_task_interaction(
        self,
        task_id: int | None = None,
        root_pipeline_id: str = "",
    ) -> dict[str, Any] | None:
        queryset = PipelineNodeSession.objects.all()
        if task_id is not None:
            node_session = queryset.filter(task_id=int(task_id)).order_by("-id").first()
            if node_session is not None:
                return self._serialize_interaction_brief(node_session)
        cleaned_pipeline_id = str(root_pipeline_id or "").strip()
        if cleaned_pipeline_id:
            node_session = (
                queryset.filter(root_pipeline_id=cleaned_pipeline_id)
                .order_by("-id")
                .first()
            )
            if node_session is not None:
                return self._serialize_interaction_brief(node_session)
        return None

    @staticmethod
    def _serialize_interaction_brief(node_session: PipelineNodeSession) -> dict[str, Any]:
        remaining_seconds: int | None = None
        if node_session.state == PipelineNodeSession.STATE_WAITING_HUMAN and node_session.wait_deadline:
            delta = (node_session.wait_deadline - timezone.now()).total_seconds()
            remaining_seconds = max(0, int(delta))
        return {
            "ai_session_id": node_session.session_id,
            "state": node_session.state,
            "waiting_human": node_session.state == PipelineNodeSession.STATE_WAITING_HUMAN,
            "wait_deadline": node_session.wait_deadline.isoformat() if node_session.wait_deadline else None,
            "remaining_seconds": remaining_seconds,
            "decision_summary": node_session.decision_summary,
            "decision_comment": node_session.decision_comment,
            "decision_source": node_session.decision_source,
            "turn_count": node_session.turn_count,
            "chat_url": f"/ai/sessions/{node_session.session_id}",
        }

    def _load_for_chat(self, user, session_id: int) -> tuple[PipelineNodeSession, Any]:
        node_session = (
            PipelineNodeSession.objects.select_related(
                "session",
                "session__user",
                "current_run",
                "decided_by",
            )
            .filter(session_id=int(session_id))
            .first()
        )
        if node_session is None:
            raise AgentRunError("流水线 AI 节点会话不存在。", code="not_found", status=404)
        project = _get_project(node_session.project_id)
        if not can_chat(user, project):
            raise AgentRunError("没有 agent.chat 权限。", code="forbidden", status=403)
        return node_session, project

    def authorize_run_stream(self, user, run_id: int) -> AgentRun:
        run = AgentRun.objects.select_related("session").filter(id=int(run_id)).first()
        if run is None:
            raise AgentRunError("运行不存在。", code="not_found", status=404)
        node_session = PipelineNodeSession.objects.filter(session_id=run.session_id).first()
        if node_session is None:
            raise AgentRunError("运行不属于流水线节点会话。", code="not_found", status=404)
        project = _get_project(node_session.project_id)
        if not can_chat(user, project):
            raise AgentRunError("没有 agent.chat 权限。", code="forbidden", status=403)
        return run

    def serialize_detail(self, user, node_session: PipelineNodeSession, project) -> dict[str, Any]:
        task = (
            TaskInstance.objects.select_related("workflow")
            .filter(id=node_session.task_id)
            .first()
        )
        agent_info = None
        try:
            agent = resolve_project_agent(project.id, node_session.session.agent_id, include_secrets=False)
            agent_info = agent.to_public_dict()
        except AgentConfigError:
            agent_info = None

        can_run = _can_run(user, project)
        remaining_seconds: int | None = None
        if node_session.state == PipelineNodeSession.STATE_WAITING_HUMAN and node_session.wait_deadline:
            delta = (node_session.wait_deadline - timezone.now()).total_seconds()
            remaining_seconds = max(0, int(delta))

        messages = [serialize_message(item) for item in node_session.session.messages.all()]
        current_run = serialize_run(node_session.current_run) if node_session.current_run else None
        is_run_active = bool(
            node_session.current_run and node_session.current_run.status in AgentRun.ACTIVE_STATUSES
        )

        return {
            "id": node_session.id,
            "session_id": node_session.session_id,
            "project_id": project.id,
            "project_name": project.name,
            "task": {
                "id": task.id,
                "name": task.name,
                "status": task.status,
                "workflow_id": task.workflow_id,
                "workflow_name": task.workflow.name if task.workflow else "",
            }
            if task
            else {
                "id": node_session.task_id,
                "name": "",
                "status": "",
                "workflow_id": None,
                "workflow_name": "",
            },
            "node": {
                "backend_node_id": node_session.backend_node_id,
                "frontend_node_id": node_session.frontend_node_id,
                "name": node_session.node_name or node_session.frontend_node_id or node_session.backend_node_id,
            },
            "state": node_session.state,
            "interactive_mode": node_session.interactive_mode,
            "turn_count": node_session.turn_count,
            "human_wait_timeout_seconds": node_session.human_wait_timeout_seconds,
            "wait_deadline": node_session.wait_deadline.isoformat() if node_session.wait_deadline else None,
            "remaining_seconds": remaining_seconds,
            "timeout_action": node_session.timeout_action,
            "decision_summary": node_session.decision_summary,
            "decision_comment": node_session.decision_comment,
            "decision_source": node_session.decision_source,
            "decided_by": _user_display(node_session.decided_by),
            "decided_at": node_session.decided_at.isoformat() if node_session.decided_at else None,
            "capabilities": list(node_session.capabilities or []),
            "execution_mode": node_session.execution_mode,
            "reasoning_effort": node_session.reasoning_effort,
            "execution_target": node_session.current_run.execution_target if node_session.current_run else "",
            "agent": agent_info,
            "session": serialize_session(
                node_session.session,
                active_run_id=node_session.current_run_id if is_run_active else None,
            ),
            "current_run": current_run,
            "messages": messages,
            "can_interact": can_run and node_session.state == PipelineNodeSession.STATE_WAITING_HUMAN,
            "can_cancel": can_run and node_session.state == PipelineNodeSession.STATE_RUNNING and is_run_active,
            "can_run": can_run,
            "read_only": node_session.state in PipelineNodeSession.TERMINAL_STATES or not can_run,
            "created_at": node_session.created_at.isoformat(),
            "updated_at": node_session.updated_at.isoformat(),
        }

    def get_detail(self, user, session_id: int) -> dict[str, Any]:
        node_session, project = self._load_for_chat(user, session_id)
        return self.serialize_detail(user, node_session, project)

    def send_message(
        self,
        user,
        session_id: int,
        *,
        prompt: str,
        model: str = "",
        reasoning_effort: str = "",
        agent_id: str = "",
        execution_target: str = "",
    ) -> dict[str, Any]:
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise AgentRunError("回复内容不能为空。")

        with transaction.atomic():
            node_session = (
                PipelineNodeSession.objects.select_for_update(of=("self",))
                .select_related("session", "session__user", "current_run", "decided_by")
                .filter(session_id=int(session_id))
                .first()
            )
            if node_session is None:
                raise AgentRunError("流水线 AI 节点会话不存在。", code="not_found", status=404)
            project = _get_project(node_session.project_id)
            _check_permission(user, project, "agent.run")

            requested_agent_id = str(agent_id or "").strip()
            if requested_agent_id and requested_agent_id != node_session.session.agent_id:
                raise AgentRunError(
                    "当前节点会话已绑定固定 Agent，运行期多轮对话不允许切换 Agent。",
                    code="agent_switch_forbidden",
                    status=400,
                )
            if node_session.state != PipelineNodeSession.STATE_WAITING_HUMAN:
                raise AgentRunError(
                    "当前节点未处于等待人工确认状态，无法继续发言。",
                    code="invalid_state",
                    status=409,
                )

            mcp_servers: list[dict[str, Any]] = []
            pinned_target = ""
            relay_virtual_key = ""
            workspace_id = None
            if node_session.node_runtime_encrypted:
                runtime_payload = json.loads(decrypt_secret(node_session.node_runtime_encrypted))
                mcp_servers = list(runtime_payload.get("mcp_servers") or [])
                pinned_target = str(runtime_payload.get("execution_target") or "").strip()
                relay_virtual_key = str(runtime_payload.get("relay_virtual_key") or "").strip()
                workspace_id = runtime_payload.get("workspace_id")

            requested_target = str(execution_target or "").strip()
            if requested_target and pinned_target and requested_target != pinned_target:
                raise AgentRunError(
                    "当前节点会话已绑定固定执行目标，运行期多轮对话不允许切换执行目标。",
                    code="execution_target_switch_forbidden",
                    status=400,
                )

            followup_caller_meta: dict[str, Any] = {
                "pipeline_id": node_session.root_pipeline_id,
                "task_id": node_session.task_id,
                "node_id": node_session.backend_node_id,
                "pipeline_node_session_id": node_session.id,
            }
            if workspace_id not in (None, ""):
                followup_caller_meta["workspace_id"] = int(workspace_id)

            commenter = _user_display(user)
            run, _ = runtime_service.start_run(
                user=node_session.session.user,
                project_id=node_session.project_id,
                session_id=node_session.session_id,
                prompt=clean_prompt,
                model=str(model or "").strip() or node_session.session.model or "",
                execution_mode=node_session.execution_mode,
                reasoning_effort=str(reasoning_effort or "").strip() or node_session.reasoning_effort,
                source="pipeline",
                quota_pool="automation",
                trusted_internal=True,
                mcp_servers=mcp_servers or None,
                caller_meta=followup_caller_meta,
                timeout_seconds=node_session.timeout_seconds,
                user_message_metadata={"commented_by": commenter} if commenter else None,
                defer_cleanup=True,
                execution_target=pinned_target,
                relay_virtual_key=relay_virtual_key,
            )
            node_session.state = PipelineNodeSession.STATE_RUNNING
            node_session.current_run = run
            node_session.turn_count = int(node_session.turn_count or 0) + 1
            node_session.wait_deadline = None
            node_session.save(
                update_fields=["state", "current_run", "turn_count", "wait_deadline", "updated_at"]
            )

        node_session.refresh_from_db()
        detail = self.serialize_detail(user, node_session, project)
        detail["run"] = serialize_run(run)
        return detail

    def decide(
        self,
        user,
        session_id: int,
        *,
        action: str,
        comment: str = "",
    ) -> dict[str, Any]:
        clean_action = str(action or "").strip().lower()
        if clean_action not in {"approve", "reject"}:
            raise AgentRunError("决策动作必须是 approve 或 reject。")

        with transaction.atomic():
            node_session = (
                PipelineNodeSession.objects.select_for_update(of=("self",))
                .select_related("session", "current_run", "decided_by")
                .filter(session_id=int(session_id))
                .first()
            )
            if node_session is None:
                raise AgentRunError("流水线 AI 节点会话不存在。", code="not_found", status=404)
            project = _get_project(node_session.project_id)
            _check_permission(user, project, "agent.run")
            if node_session.state != PipelineNodeSession.STATE_WAITING_HUMAN:
                raise AgentRunError(
                    "当前节点不处于等待人工确认状态，无法提交决策。",
                    code="invalid_state",
                    status=409,
                )

            node_session.state = (
                PipelineNodeSession.STATE_APPROVED
                if clean_action == "approve"
                else PipelineNodeSession.STATE_REJECTED
            )
            node_session.decision_comment = str(comment or "").strip()
            node_session.decided_by = user
            node_session.decided_at = timezone.now()
            node_session.decision_source = PipelineNodeSession.DECISION_SOURCE_HUMAN
            node_session.wait_deadline = None
            node_session.save(
                update_fields=[
                    "state",
                    "decision_comment",
                    "decided_by",
                    "decided_at",
                    "decision_source",
                    "wait_deadline",
                    "updated_at",
                ]
            )

        return self.serialize_detail(user, node_session, project)

    def cancel_run(self, user, run_id: int) -> dict[str, Any]:
        run = AgentRun.objects.filter(id=int(run_id)).first()
        if run is None:
            raise AgentRunError("运行不存在。", code="not_found", status=404)
        with transaction.atomic():
            node_session = (
                PipelineNodeSession.objects.select_for_update(of=("self",))
                .select_related("session", "current_run", "decided_by")
                .filter(session_id=run.session_id)
                .first()
            )
            if node_session is None:
                raise AgentRunError("运行不属于流水线节点会话。", code="not_found", status=404)
            project = _get_project(node_session.project_id)
            _check_permission(user, project, "agent.run")
            runtime_service.cancel_run_by_id(run_id=run.id)
            if (
                node_session.interactive_mode != PipelineNodeSession.MODE_AUTO
                and node_session.state == PipelineNodeSession.STATE_RUNNING
            ):
                node_session.state = PipelineNodeSession.STATE_WAITING_HUMAN
                node_session.wait_deadline = timezone.now() + timedelta(
                    seconds=node_session.human_wait_timeout_seconds
                )
                node_session.save(update_fields=["state", "wait_deadline", "updated_at"])

        node_session.refresh_from_db()
        return self.serialize_detail(user, node_session, project)

    def cancel_for_pipeline(self, pipeline_id: str) -> None:
        clean_id = str(pipeline_id or "").strip()
        if not clean_id:
            return
        sessions = list(
            PipelineNodeSession.objects.select_related("current_run").filter(
                root_pipeline_id=clean_id,
                state__in=PipelineNodeSession.ACTIVE_STATES,
            )
        )
        for node_session in sessions:
            if (
                node_session.current_run is not None
                and node_session.current_run.status in AgentRun.ACTIVE_STATUSES
            ):
                runtime_service.cancel_run_by_id(run_id=node_session.current_run.id)
            PipelineNodeSession.objects.filter(
                id=node_session.id,
                state__in=PipelineNodeSession.ACTIVE_STATES,
            ).update(
                state=PipelineNodeSession.STATE_CANCELLED,
                wait_deadline=None,
                updated_at=timezone.now(),
            )
            cleanup_pipeline_node_session(node_session)


pipeline_session_service = PipelineSessionService()
