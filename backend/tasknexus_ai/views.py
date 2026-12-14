"""普通 HTTP 接口（gunicorn）。长连接（SSE、同步等待）在 stream_views.py，挂在 /api/stream/ 下由 daphne 承载。"""

from __future__ import annotations

import logging
from functools import wraps

from django.db import transaction
from django.shortcuts import get_object_or_404
from plugin_system.sdk.services import get_service
from projects.models import Project
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from users.authentication import PersonalAccessTokenAuthentication

from .config_schema import get_project_default_agent_id, list_project_agents
from .models import AgentRun, ChatSession
from .serializers import serialize_message, serialize_run, serialize_session, serialize_sessions
from .services import AgentRunError, registry_service, runtime_service
from .services.runtime import can_chat

logger = logging.getLogger("django")


def handle_errors(method):
    @wraps(method)
    def wrapper(self, request, *args, **kwargs):
        try:
            return method(self, request, *args, **kwargs)
        except AgentRunError as exc:
            return Response(exc.to_dict(), status=exc.status)

    return wrapper


def _visible_projects(user):
    queryset = (
        Project.objects.all()
        if getattr(user, "platform_role", "") == "OWNER"
        else Project.objects.filter(members__user=user).distinct()
    )
    return [project for project in queryset.order_by("id") if can_chat(user, project)]


def _start_kwargs(request, source: str) -> dict:
    data = request.data if isinstance(request.data, dict) else {}
    kwargs = {
        "user": request.user,
        "project_id": data.get("project_id"),
        "prompt": data.get("prompt") or "",
        "agent_id": str(data.get("agent_id") or ""),
        "session_id": data.get("session_id"),
        "external_session_key": str(data.get("external_session_key") or ""),
        "native_session_id": str(data.get("native_session_id") or ""),
        "model": str(data.get("model") or ""),
        "source": source,
    }
    if "knowledge_dataset_ids" in data and isinstance(data.get("knowledge_dataset_ids"), list):
        kwargs["knowledge_dataset_ids"] = data["knowledge_dataset_ids"]
    if "knowledge_retrieval_mode" in data:
        kwargs["knowledge_retrieval_mode"] = str(data.get("knowledge_retrieval_mode") or "")
    return kwargs


def _own_session(user, pk, *, source: str | None = None) -> ChatSession:
    queryset = ChatSession.objects.filter(user=user)
    if source is not None:
        queryset = queryset.filter(source=source)
    return get_object_or_404(queryset, pk=pk)


def _parse_optional_project_id(raw) -> int | None:
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise AgentRunError("无效的 project_id。")


def _delete_session(user, pk, *, source: str | None = None) -> Response:
    with transaction.atomic():
        queryset = ChatSession.objects.select_for_update().filter(user=user)
        if source is not None:
            queryset = queryset.filter(source=source)
        session = get_object_or_404(queryset, pk=pk)
        if AgentRun.objects.filter(session=session, status__in=AgentRun.ACTIVE_STATUSES).exists():
            return Response({"error": "该会话有进行中的运行，请先停止。", "code": "session_busy"}, status=status.HTTP_409_CONFLICT)
        session.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Web（JWT）
# ---------------------------------------------------------------------------


class ChatProjectsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        kb_service = get_service("knowledge.retrieval")
        list_kb = kb_service.get("list_accessible_datasets") if isinstance(kb_service, dict) else None
        items = []
        for project in _visible_projects(request.user):
            agents = list_project_agents(project.id)
            datasets = []
            if callable(list_kb):
                try:
                    datasets = list_kb(request.user, project_id=project.id, include_shared=True)
                except Exception:
                    datasets = []
            items.append(
                {
                    "id": project.id,
                    "name": project.name,
                    "default_agent_id": get_project_default_agent_id(project.id),
                    "agents": [agent.to_public_dict() for agent in agents],
                    "knowledge_available": callable(list_kb),
                    "knowledge_datasets": datasets,
                }
            )
        return Response(items)


class ChatSessionsView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request):
        sessions = ChatSession.objects.filter(user=request.user, source="web")
        project_id = _parse_optional_project_id(request.query_params.get("project_id"))
        if project_id is not None:
            sessions = sessions.filter(project_id=project_id)
        return Response(serialize_sessions(sessions))


class ChatMessagesView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        session = _own_session(request.user, pk, source="web")
        return Response([serialize_message(message) for message in session.messages.all()])


class ChatSessionManageView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        session = _own_session(request.user, pk, source="web")
        title = str(request.data.get("title") or "").strip()
        if not title:
            return Response({"error": "标题不能为空。", "code": "invalid"}, status=status.HTTP_400_BAD_REQUEST)
        session.title = title[:255]
        session.save(update_fields=["title", "updated_at"])
        return Response(serialize_session(session))

    def delete(self, request, pk):
        return _delete_session(request.user, pk, source="web")


class ChatRunsView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request):
        run, session = runtime_service.start_run(**_start_kwargs(request, "web"))
        return Response(
            {"run": serialize_run(run), "session": serialize_session(session, active_run_id=run.id)},
            status=status.HTTP_201_CREATED,
        )


class ChatRunDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request, pk):
        return Response(serialize_run(runtime_service.get_run(user=request.user, run_id=pk)))


class ChatRunCancelView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, pk):
        return Response(serialize_run(runtime_service.cancel_run(user=request.user, run_id=pk)))


class ProvidersView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(registry_service.list_providers())


class AgentsView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request):
        return Response(registry_service.list_agents(request.user, request.query_params.get("project_id")))


class AgentCheckView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request):
        agent_id = str(request.data.get("agent_id") or "").strip()
        if not agent_id:
            return Response({"error": "agent_id 不能为空。", "code": "invalid"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(registry_service.check_agent(request.user, agent_id, request.data.get("project_id")))


class AgentModelsView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        return Response(
            registry_service.list_agent_models(
                request.user,
                agent_id=str(data.get("agent_id") or "").strip(),
                project_id=data.get("project_id"),
                provider_key=str(data.get("provider") or "").strip(),
                runner=str(data.get("runner") or "").strip() if "runner" in data else None,
                executable=str(data.get("executable") or "").strip(),
                home_dir=str(data.get("home_dir") or "").strip(),
                credentials=data.get("credentials") if "credentials" in data else None,
                secret_env=data.get("secret_env") if "secret_env" in data else None,
                env=data.get("env") if "env" in data else None,
                options=data.get("options") if "options" in data else None,
            )
        )


# ---------------------------------------------------------------------------
# 外部（PAT）
# ---------------------------------------------------------------------------


class PublicView(APIView):
    authentication_classes = [PersonalAccessTokenAuthentication]
    permission_classes = [IsAuthenticated]


class PublicAgentsView(PublicView):
    @handle_errors
    def get(self, request):
        project_id = request.query_params.get("project_id")
        if project_id in (None, ""):
            raise AgentRunError("缺少必填参数 project_id。")
        return Response(registry_service.list_agents(request.user, project_id))


class PublicRunsView(PublicView):
    @handle_errors
    def post(self, request):
        run, session = runtime_service.start_run(**_start_kwargs(request, "api"))
        return Response(
            {"run": serialize_run(run), "session": serialize_session(session, active_run_id=run.id)},
            status=status.HTTP_201_CREATED,
        )


class PublicRunDetailView(PublicView):
    @handle_errors
    def get(self, request, pk):
        return Response(serialize_run(runtime_service.get_run(user=request.user, run_id=pk)))


class PublicRunCancelView(PublicView):
    @handle_errors
    def post(self, request, pk):
        return Response(serialize_run(runtime_service.cancel_run(user=request.user, run_id=pk)))


class PublicSessionsView(PublicView):
    @handle_errors
    def get(self, request):
        sessions = ChatSession.objects.filter(user=request.user)
        project_id = _parse_optional_project_id(request.query_params.get("project_id"))
        if project_id is not None:
            sessions = sessions.filter(project_id=project_id)
        return Response(serialize_sessions(sessions))


class PublicSessionDetailView(PublicView):
    def get(self, request, pk):
        session = _own_session(request.user, pk)
        payload = serialize_session(session)
        payload["messages"] = [serialize_message(message) for message in session.messages.all()]
        return Response(payload)

    def delete(self, request, pk):
        return _delete_session(request.user, pk)
