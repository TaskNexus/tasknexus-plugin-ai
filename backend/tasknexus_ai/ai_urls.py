from django.urls import path

from . import views

urlpatterns = [
    path("providers/", views.ProvidersView.as_view(), name="ai-providers"),
    path("agents/", views.AgentsView.as_view(), name="ai-agents"),
    path("agents/check/", views.AgentCheckView.as_view(), name="ai-agents-check"),
    path("agents/models/", views.AgentModelsView.as_view(), name="ai-agents-models"),
    path("runners/health/", views.RunnerHealthView.as_view(), name="ai-runners-health"),
    path("agents/auth/status/", views.AgentAuthStatusView.as_view(), name="ai-agents-auth-status"),
    path("agents/auth/logout/", views.AgentAuthLogoutView.as_view(), name="ai-agents-auth-logout"),
    path("agents/auth/login/start/", views.AgentAuthLoginStartView.as_view(), name="ai-agents-auth-login-start"),
    path("agents/auth/login/<str:session_id>/", views.AgentAuthLoginPollView.as_view(), name="ai-agents-auth-login-poll"),
    path("agents/auth/login/<str:session_id>/input/", views.AgentAuthLoginInputView.as_view(), name="ai-agents-auth-login-input"),
    path("agents/auth/login/<str:session_id>/cancel/", views.AgentAuthLoginCancelView.as_view(), name="ai-agents-auth-login-cancel"),
    path("pipeline-sessions/<int:session_id>/", views.PipelineSessionDetailView.as_view(), name="ai-pipeline-session-detail"),
    path("pipeline-sessions/<int:session_id>/messages/", views.PipelineSessionMessageView.as_view(), name="ai-pipeline-session-messages"),
    path("pipeline-sessions/<int:session_id>/decide/", views.PipelineSessionDecideView.as_view(), name="ai-pipeline-session-decide"),
    path("pipeline-sessions/runs/<int:run_id>/cancel/", views.PipelineSessionRunCancelView.as_view(), name="ai-pipeline-session-run-cancel"),
    path("gateway/keys/", views.GatewayVirtualKeysView.as_view(), name="ai-gateway-keys"),
    path("gateway/keys/<int:key_id>/revoke/", views.GatewayVirtualKeyRevokeView.as_view(), name="ai-gateway-key-revoke"),
    path("gateway/usage/", views.GatewayUsageView.as_view(), name="ai-gateway-usage"),
]
