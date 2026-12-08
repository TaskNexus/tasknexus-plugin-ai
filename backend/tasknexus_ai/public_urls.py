from django.urls import path

from . import views

urlpatterns = [
    path("agents/", views.PublicAgentsView.as_view(), name="ai-public-agents"),
    path("runs/", views.PublicRunsView.as_view(), name="ai-public-runs"),
    path("runs/<int:pk>/", views.PublicRunDetailView.as_view(), name="ai-public-run"),
    path("runs/<int:pk>/cancel/", views.PublicRunCancelView.as_view(), name="ai-public-run-cancel"),
    path("sessions/", views.PublicSessionsView.as_view(), name="ai-public-sessions"),
    path("sessions/<int:pk>/", views.PublicSessionDetailView.as_view(), name="ai-public-session"),
]
