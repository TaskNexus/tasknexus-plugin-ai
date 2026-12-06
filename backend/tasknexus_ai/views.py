import json
import logging

from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from projects.models import Project
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .config_schema import get_project_model_groups
from .mcp.mcp_client import MCPClient
from .models import ChatSession
from .serializers import ChatMessageSerializer, ChatSessionSerializer
from .services import ChatService

logger = logging.getLogger("django")


class ChatViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    @action(detail=False, methods=["get"], url_path="projects")
    def projects(self, request):
        user = request.user
        queryset = (
            Project.objects.all()
            if getattr(user, "platform_role", "") == "OWNER"
            else Project.objects.filter(members__user=user).distinct()
        )
        items = []
        for project in queryset.order_by("id"):
            groups = [
                {
                    "title": group.get("title", ""),
                    "enabled": bool(group.get("enabled", True)),
                    "models": group.get("models") if isinstance(group.get("models"), list) else [],
                }
                for group in get_project_model_groups(project.id, include_secrets=False)
            ]
            items.append({"id": project.id, "name": project.name, "model_groups": groups})
        return Response(items)

    @action(detail=False, methods=["get", "post"], url_path="sessions")
    def sessions(self, request):
        if request.method == "GET":
            sessions = ChatSession.objects.filter(user=request.user)
            return Response(ChatSessionSerializer(sessions, many=True).data)
        serializer = ChatSessionSerializer(data=request.data, context={"request": request})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["get"], url_path="messages")
    def get_messages(self, request, pk=None):
        session = get_object_or_404(ChatSession, pk=pk, user=request.user)
        return Response(ChatMessageSerializer(session.messages.all(), many=True).data)

    @action(detail=True, methods=["patch", "delete"], url_path="session")
    def manage_session(self, request, pk=None):
        session = get_object_or_404(ChatSession, pk=pk, user=request.user)
        if request.method == "DELETE":
            session.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        title = request.data.get("title")
        if title:
            session.title = title
            session.save()
            return Response(ChatSessionSerializer(session).data)
        return Response({"error": "标题不能为空。"}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=["post"], url_path="completions")
    def completions(self, request):
        data = request.data
        project_id = data.get("project_id")
        model_group_name = data.get("model_group")
        model_name = data.get("model")
        messages_payload = data.get("messages", [])
        session_id = data.get("session_id")

        user_content = None
        if messages_payload:
            last_message = messages_payload[-1]
            if last_message.get("role") == "user":
                user_content = last_message.get("content")

        if not all([project_id, model_group_name]):
            return Response(
                {"error": "缺少必填字段：project_id、model_group。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            service = ChatService(
                user=request.user,
                session_id=session_id,
                project_id=project_id,
                model_group=model_group_name,
                model_name=model_name,
            )
            return Response(
                service.process_message(
                    user_content=user_content,
                    messages_payload=messages_payload,
                )
            )
        except Project.DoesNotExist:
            return Response({"error": "项目不存在。"}, status=status.HTTP_404_NOT_FOUND)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            logger.exception("Chat completion failed")
            return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=["post"], url_path="completions/stream")
    def completions_stream(self, request):
        data = request.data
        project_id = data.get("project_id")
        model_group_name = data.get("model_group")
        model_name = data.get("model")
        messages_payload = data.get("messages", [])
        session_id = data.get("session_id")

        user_content = None
        if messages_payload:
            last_message = messages_payload[-1]
            if last_message.get("role") == "user":
                user_content = last_message.get("content")

        if not all([project_id, model_group_name]):
            return Response(
                {"error": "缺少必填字段：project_id、model_group。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        def event_stream():
            try:
                service = ChatService(
                    user=request.user,
                    session_id=session_id,
                    project_id=project_id,
                    model_group=model_group_name,
                    model_name=model_name,
                )
                for event in service.process_message_stream(
                    user_content=user_content,
                    messages_payload=messages_payload,
                ):
                    yield f"data: {json.dumps(event)}\n\n"
            except Exception as exc:
                logger.exception("Streaming chat completion failed")
                yield f"data: {json.dumps({'type': 'error', 'error': str(exc)})}\n\n"

        response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


class AgentViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    @action(detail=False, methods=["post"], url_path="chat")
    def chat(self, request):
        data = request.data
        project_id = data.get("project_id")
        model_group_name = data.get("model_group")
        model_name = data.get("model")
        messages_payload = data.get("messages", [])
        session_id = data.get("session_id")

        user_content = None
        if messages_payload:
            last_message = messages_payload[-1]
            if last_message.get("role") == "user":
                user_content = last_message.get("content")

        if not all([project_id, model_group_name]):
            return Response(
                {"error": "缺少必填字段：project_id、model_group。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            service = ChatService(
                user=request.user,
                session_id=session_id,
                project_id=project_id,
                model_group=model_group_name,
                model_name=model_name,
            )
            return Response(
                service.process_message(
                    user_content=user_content,
                    messages_payload=messages_payload,
                )
            )
        except Exception as exc:
            logger.exception("Agent chat failed")
            return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class MCPTestConnectionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        server_url = request.data.get("url", "")
        if not server_url:
            return Response({"detail": "MCP 服务地址不能为空。"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            client = MCPClient(server_url, timeout=10)
            tools = client.list_tools()
            return Response(
                {
                    "success": True,
                    "tools_count": len(tools),
                    "tools": [
                        {
                            "name": tool.get("name", ""),
                            "description": tool.get("description", "")[:100],
                        }
                        for tool in tools
                    ],
                }
            )
        except Exception as exc:
            logger.exception("MCP connection test failed for %s", server_url)
            return Response({"success": False, "error": str(exc)}, status=status.HTTP_200_OK)
