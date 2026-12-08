from django.urls import path

from . import views

urlpatterns = [
    path("projects/", views.ChatProjectsView.as_view(), name="ai-chat-projects"),
    path("sessions/", views.ChatSessionsView.as_view(), name="ai-chat-sessions"),
    path("<int:pk>/messages/", views.ChatMessagesView.as_view(), name="ai-chat-messages"),
    path("<int:pk>/session/", views.ChatSessionManageView.as_view(), name="ai-chat-session"),
    path("runs/", views.ChatRunsView.as_view(), name="ai-chat-runs"),
    path("runs/<int:pk>/", views.ChatRunDetailView.as_view(), name="ai-chat-run"),
    path("runs/<int:pk>/cancel/", views.ChatRunCancelView.as_view(), name="ai-chat-run-cancel"),
]
