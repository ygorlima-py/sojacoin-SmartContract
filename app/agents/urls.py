"""URL routes for the conversational AI agents app."""

from __future__ import annotations

from django.urls import URLPattern, path

from agents.views import (
    AgentChatPageView,
    AgentChatSubmitView,
    AgentRunApproveView,
    AgentRunCancelView,
    AgentThreadArchiveView,
    AgentThreadDetailView,
    AgentThreadListCreateView,
    AgentWorkspaceRedirectView,
    run_stream_view,
)

app_name = "agents"

urlpatterns: list[URLPattern] = [
    path("", AgentWorkspaceRedirectView.as_view(), name="index"),
    path("<int:company_id>/", AgentChatPageView.as_view(), name="chat"),
    path(
        "<int:company_id>/threads/<str:thread_id>/",
        AgentChatPageView.as_view(),
        name="thread_page",
    ),
    path(
        "<int:company_id>/api/threads/",
        AgentThreadListCreateView.as_view(),
        name="thread_list",
    ),
    path(
        "<int:company_id>/api/threads/<str:thread_id>/",
        AgentThreadDetailView.as_view(),
        name="thread_detail",
    ),
    path(
        "<int:company_id>/api/threads/<str:thread_id>/archive/",
        AgentThreadArchiveView.as_view(),
        name="thread_archive",
    ),
    path(
        "<int:company_id>/api/chat/submit/",
        AgentChatSubmitView.as_view(),
        name="chat_submit",
    ),
    path(
        "<int:company_id>/api/runs/<str:run_id>/stream/",
        run_stream_view,
        name="run_stream",
    ),
    path(
        "<int:company_id>/api/runs/<str:run_id>/cancel/",
        AgentRunCancelView.as_view(),
        name="run_cancel",
    ),
    path(
        "<int:company_id>/api/runs/<str:run_id>/approve/",
        AgentRunApproveView.as_view(),
        name="run_approve",
    ),
]
