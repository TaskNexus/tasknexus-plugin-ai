from django.urls import path

from . import stream_views
from .services import relay_gateway

urlpatterns = [
    path("runs/<int:pk>/events/", stream_views.web_run_events, name="ai-stream-run-events"),
    path(
        "pipeline-sessions/runs/<int:run_id>/events/",
        stream_views.pipeline_session_run_events,
        name="ai-stream-pipeline-session-run-events",
    ),
    path("gateway/models", relay_gateway.gateway_models_view, name="ai-gateway-models-root"),
    path("gateway/v1/models", relay_gateway.gateway_models_view, name="ai-gateway-models"),
    path("gateway/v1/models/", relay_gateway.gateway_models_view, name="ai-gateway-models-slash"),
    path("gateway/messages", relay_gateway.gateway_anthropic_messages_view, name="ai-gateway-messages-root"),
    path("gateway/v1/messages", relay_gateway.gateway_anthropic_messages_view, name="ai-gateway-messages"),
    path(
        "gateway/v1/messages/count_tokens",
        relay_gateway.gateway_anthropic_count_tokens_view,
        name="ai-gateway-messages-count-tokens",
    ),
    path(
        "gateway/chat/completions",
        relay_gateway.gateway_openai_chat_view,
        name="ai-gateway-chat-completions-root",
    ),
    path(
        "gateway/v1/chat/completions",
        relay_gateway.gateway_openai_chat_view,
        name="ai-gateway-chat-completions",
    ),
    path("gateway/responses", relay_gateway.gateway_openai_responses_view, name="ai-gateway-responses-root"),
    path("gateway/v1/responses", relay_gateway.gateway_openai_responses_view, name="ai-gateway-responses"),
    path(
        "gateway/v1beta/models/<path:rest>",
        relay_gateway.gateway_gemini_models_view,
        name="ai-gateway-gemini-models",
    ),
    path(
        "relay/projects/<int:project_id>/<str:agent_id>/<path:subpath>",
        relay_gateway.relay_project_agent_view,
        name="ai-relay-project-agent",
    ),
    path(
        "relay/<str:agent_id>/<path:subpath>",
        relay_gateway.relay_agent_view,
        name="ai-relay-agent",
    ),
]
