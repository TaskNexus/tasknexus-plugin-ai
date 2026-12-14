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
]
