"""普通 HTTP 接口（gunicorn）。长连接（SSE、同步等待）在 stream_views.py，挂在 /api/stream/ 下由 daphne 承载。"""

from __future__ import annotations

import logging
from functools import wraps

from django.db import transaction
from django.shortcuts import get_object_or_404
from plugin_system.sdk.services import list_services
from projects.models import Project
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from users.authentication import PersonalAccessTokenAuthentication

from .config_schema import get_project_default_agent_id, list_project_agents
from .models import AgentRun, ChatSession
from .serializers import serialize_message, serialize_run, serialize_session, serialize_sessions
from .services import AgentRunError, auth_service, registry_service, runtime_service
from .services.runtime import CONTEXT_PROVIDER_SERVICE_PREFIX, can_chat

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


def parse_start_run_payload(data: Any, *, user, source: str) -> dict:
    payload = data if isinstance(data, dict) else {}
    kwargs: dict = {
        "user": user,
        "project_id": payload.get("project_id"),
        "prompt": payload.get("prompt") or "",
        "agent_id": str(payload.get("agent_id") or ""),
        "session_id": payload.get("session_id"),
        "external_session_key": str(payload.get("external_session_key") or ""),
        "native_session_id": str(payload.get("native_session_id") or ""),
        "model": str(payload.get("model") or ""),
        "execution_mode": str(payload.get("execution_mode") or ""),
        "reasoning_effort": str(payload.get("reasoning_effort") or ""),
        "source": source,
        "quota_pool": "user",
        "trusted_internal": False,
    }
    if "options" in payload and payload.get("options") is not None:
        kwargs["options"] = payload["options"]
    if "timeout_seconds" in payload and payload.get("timeout_seconds") not in (None, ""):
        kwargs["timeout_seconds"] = payload["timeout_seconds"]
    if "mcp_servers" in payload and payload.get("mcp_servers") is not None:
        kwargs["mcp_servers"] = payload["mcp_servers"]
    if "context_attachments" in payload and payload.get("context_attachments") is not None:
        kwargs["context_attachments"] = payload["context_attachments"]
    if "knowledge_dataset_ids" in payload and payload.get("knowledge_dataset_ids") is not None:
        kwargs["knowledge_dataset_ids"] = payload["knowledge_dataset_ids"]
    if "knowledge_retrieval_mode" in payload:
        kwargs["knowledge_retrieval_mode"] = str(payload.get("knowledge_retrieval_mode") or "")
    return kwargs


def _start_kwargs(request, source: str) -> dict:
    return parse_start_run_payload(request.data, user=request.user, source=source)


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
        context_services = list_services(CONTEXT_PROVIDER_SERVICE_PREFIX)
        items = []
        for project in _visible_projects(request.user):
            agents = list_project_agents(project.id)
            context_providers: dict[str, dict] = {}
            for service_name, service in context_services.items():
                provider_key = service_name[len(CONTEXT_PROVIDER_SERVICE_PREFIX):]
                list_fn = getattr(service, "list_project_resources", None)
                if not provider_key or not callable(list_fn):
                    continue
                try:
                    resources = list_fn(request.user, project.id) or []
                except Exception:
                    resources = []
                context_providers[provider_key] = {
                    "available": True,
                    "resources": resources,
                }
            kb_provider = context_providers.get("knowledge")
            items.append(
                {
                    "id": project.id,
                    "name": project.name,
                    "default_agent_id": get_project_default_agent_id(project.id),
                    "agents": [agent.to_public_dict() for agent in agents],
                    "context_providers": context_providers,
                    "knowledge_available": bool(kb_provider and kb_provider.get("available")),
                    "knowledge_datasets": list(kb_provider.get("resources") or []) if kb_provider else [],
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
        data = request.data if isinstance(request.data, dict) else {}
        agent_id = str(data.get("agent_id") or "").strip()
        if not agent_id:
            return Response({"error": "agent_id 不能为空。", "code": "invalid"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            registry_service.check_agent(
                request.user,
                agent_id,
                data.get("project_id"),
                client_agent_id=data.get("client_agent_id"),
            )
        )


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
                client_agent_id=data.get("client_agent_id"),
                executable=str(data.get("executable") or "").strip(),
            )
        )


class AgentAuthStatusView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        return Response(
            auth_service.get_agent_auth_status(
                request.user,
                client_agent_id=data.get("client_agent_id"),
                provider_key=str(data.get("provider") or "").strip(),
                agent_id=str(data.get("agent_id") or "").strip(),
            )
        )


class AgentAuthLogoutView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        return Response(
            auth_service.logout_agent(
                request.user,
                client_agent_id=data.get("client_agent_id"),
                provider_key=str(data.get("provider") or "").strip(),
                agent_id=str(data.get("agent_id") or "").strip(),
            )
        )


class AgentAuthLoginStartView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        login_options = data.get("login_options") if isinstance(data.get("login_options"), dict) else {}
        return Response(
            auth_service.start_auth_login(
                request.user,
                client_agent_id=data.get("client_agent_id"),
                provider_key=str(data.get("provider") or "").strip(),
                agent_id=str(data.get("agent_id") or "").strip(),
                login_options=login_options,
            )
        )


class AgentAuthLoginPollView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request, session_id: str):
        raw_offset = request.query_params.get("offset") or "0"
        try:
            offset = max(0, int(raw_offset))
        except (TypeError, ValueError):
            raise AgentRunError("offset 必须是非负整数。")
        return Response(auth_service.poll_auth_login(request.user, session_id, offset=offset))


class AgentAuthLoginInputView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, session_id: str):
        data = request.data if isinstance(request.data, dict) else {}
        if "data" not in data:
            return Response({"error": "缺少 data 字段。", "code": "invalid"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(auth_service.send_auth_login_input(request.user, session_id, data.get("data")))


class AgentAuthLoginCancelView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, session_id: str):
        return Response(auth_service.cancel_auth_login(request.user, session_id))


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


class PipelineSessionDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request, session_id: int):
        from .services.pipeline_sessions import pipeline_session_service

        return Response(pipeline_session_service.get_detail(request.user, session_id))


class PipelineSessionMessageView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, session_id: int):
        from .services.pipeline_sessions import pipeline_session_service

        payload = request.data if isinstance(request.data, dict) else {}
        detail = pipeline_session_service.send_message(
            request.user,
            session_id,
            prompt=str(payload.get("prompt") or ""),
            model=str(payload.get("model") or ""),
            reasoning_effort=str(payload.get("reasoning_effort") or ""),
            agent_id=str(payload.get("agent_id") or ""),
            execution_target=str(payload.get("execution_target") or ""),
        )
        return Response(detail, status=status.HTTP_201_CREATED)


class PipelineSessionDecideView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, session_id: int):
        from .services.pipeline_sessions import pipeline_session_service

        payload = request.data if isinstance(request.data, dict) else {}
        detail = pipeline_session_service.decide(
            request.user,
            session_id,
            action=str(payload.get("action") or ""),
            comment=str(payload.get("comment") or ""),
        )
        return Response(detail)


class PipelineSessionRunCancelView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, run_id: int):
        from .services.pipeline_sessions import pipeline_session_service

        detail = pipeline_session_service.cancel_run(request.user, run_id)
        return Response(detail)


class MachineAccountAgentsView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request):
        from .services.machine_accounts import list_ai_client_agents

        feature = str(request.query_params.get("feature", "ai") or "").strip()
        return Response(
            list_ai_client_agents(
                request.user,
                project_id=request.query_params.get("project_id"),
                feature=feature,
            )
        )


class MachineAccountListView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request):
        from .services.machine_accounts import list_machine_accounts

        return Response(
            list_machine_accounts(
                request.user,
                client_agent_id=request.query_params.get("client_agent_id"),
                provider_key=str(request.query_params.get("provider_key") or "").strip(),
            )
        )

    @handle_errors
    def post(self, request):
        from .services.machine_accounts import create_machine_account

        payload = dict(request.data) if isinstance(request.data, dict) else {}
        return Response(create_machine_account(request.user, payload), status=status.HTTP_201_CREATED)


class MachineAccountDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def get(self, request, account_id: int):
        from .services.machine_accounts import get_machine_account

        return Response(get_machine_account(request.user, account_id))

    @handle_errors
    def patch(self, request, account_id: int):
        from .services.machine_accounts import update_machine_account

        payload = dict(request.data) if isinstance(request.data, dict) else {}
        return Response(update_machine_account(request.user, account_id, payload))

    @handle_errors
    def delete(self, request, account_id: int):
        from .services.machine_accounts import delete_machine_account

        delete_machine_account(request.user, account_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MachineAccountCheckView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, account_id: int):
        from .services.machine_accounts import check_machine_account

        data = request.data if isinstance(request.data, dict) else {}
        return Response(
            check_machine_account(
                request.user,
                account_id,
                executable=str(data.get("executable") or "").strip(),
            )
        )


class MachineAccountModelsView(APIView):
    permission_classes = [IsAuthenticated]

    @handle_errors
    def post(self, request, account_id: int):
        from .services.machine_accounts import list_machine_account_models

        data = request.data if isinstance(request.data, dict) else {}
        return Response(
            list_machine_account_models(
                request.user,
                account_id,
                executable=str(data.get("executable") or "").strip(),
            )
        )
