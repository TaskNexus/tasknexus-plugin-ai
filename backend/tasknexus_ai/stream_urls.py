from django.urls import path

from . import stream_views

urlpatterns = [
    path("runs/<int:pk>/events/", stream_views.web_run_events, name="ai-stream-run-events"),
]
