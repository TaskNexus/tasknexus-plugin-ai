from django.urls import path

from . import stream_views

urlpatterns = [
    path("runs/<int:pk>/events/", stream_views.web_run_events, name="ai-stream-run-events"),
    path(
        "pipeline-sessions/runs/<int:run_id>/events/",
        stream_views.pipeline_session_run_events,
        name="ai-stream-pipeline-session-run-events",
    ),
]
