from django.urls import path

from .views import MCPTestConnectionView

urlpatterns = [
    path("test/", MCPTestConnectionView.as_view(), name="mcp-test"),
]
