from django.urls import path

from . import views

urlpatterns = [
    path("providers/", views.ProvidersView.as_view(), name="ai-providers"),
    path("agents/", views.AgentsView.as_view(), name="ai-agents"),
    path("agents/check/", views.AgentCheckView.as_view(), name="ai-agents-check"),
]
