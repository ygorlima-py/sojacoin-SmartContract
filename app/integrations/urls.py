"""URL routes for shared integrations endpoints (OCR async task polling)."""

from django.urls import path

from integrations.views import OCRTaskStatusView

app_name = "integrations"

urlpatterns = [
    path(
        "ocr/tasks/<str:task_id>/",
        OCRTaskStatusView.as_view(),
        name="ocr_task_status",
    ),
]
