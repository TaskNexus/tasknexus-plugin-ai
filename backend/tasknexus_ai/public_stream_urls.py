from django.urls import path

from . import stream_views

urlpatterns = [
    path("runs/<int:pk>/events/", stream_views.public_run_events, name="ai-public-stream-run-events"),
    path("invoke/", stream_views.public_invoke, name="ai-public-stream-invoke"),
]
