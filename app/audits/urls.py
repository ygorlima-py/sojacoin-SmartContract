"""Routes for unit audit status, drafts, submissions and auditor assignment."""

from django.urls import path

from .views import (
    UnitAuditDetailView,
    UnitAuditReportDiscardView,
    UnitAuditReportFileView,
    UnitAuditReportFormView,
    UnitAuditSubmissionConfirmView,
    UnitAuditSubmissionHashView,
    UnitAuditSubmissionPrepareView,
    UnitAuditSubmissionRejectedView,
    UnitAuditSubmissionStartedView,
    UnitAuditorAssignmentConfirmView,
    UnitAuditorAssignmentHashView,
    UnitAuditorAssignmentPrepareView,
    UnitAuditorAssignmentRejectedView,
    UnitAuditorAssignmentStartedView,
)

app_name = "audits"

urlpatterns = [
    path("", UnitAuditDetailView.as_view(), name="unit_detail"),
    path("reports/new/", UnitAuditReportFormView.as_view(), name="report_create"),
    path("reports/<int:report_id>/edit/", UnitAuditReportFormView.as_view(), name="report_edit"),
    path("reports/<int:report_id>/discard/", UnitAuditReportDiscardView.as_view(), name="report_discard"),
    path("reports/<int:report_id>/file/", UnitAuditReportFileView.as_view(), name="report_file"),
    path(
        "reports/<int:report_id>/attempts/prepare/",
        UnitAuditSubmissionPrepareView.as_view(),
        name="submission_prepare",
    ),
    path(
        "attempts/<int:attempt_id>/started/",
        UnitAuditSubmissionStartedView.as_view(),
        name="submission_started",
    ),
    path(
        "attempts/<int:attempt_id>/rejected/",
        UnitAuditSubmissionRejectedView.as_view(),
        name="submission_rejected",
    ),
    path(
        "attempts/<int:attempt_id>/hash/",
        UnitAuditSubmissionHashView.as_view(),
        name="submission_hash",
    ),
    path(
        "attempts/<int:attempt_id>/confirm/",
        UnitAuditSubmissionConfirmView.as_view(),
        name="submission_confirm",
    ),
    path(
        "assignments/prepare/",
        UnitAuditorAssignmentPrepareView.as_view(),
        name="assignment_prepare",
    ),
    path(
        "assignments/<int:attempt_id>/started/",
        UnitAuditorAssignmentStartedView.as_view(),
        name="assignment_started",
    ),
    path(
        "assignments/<int:attempt_id>/rejected/",
        UnitAuditorAssignmentRejectedView.as_view(),
        name="assignment_rejected",
    ),
    path(
        "assignments/<int:attempt_id>/hash/",
        UnitAuditorAssignmentHashView.as_view(),
        name="assignment_hash",
    ),
    path(
        "assignments/<int:attempt_id>/confirm/",
        UnitAuditorAssignmentConfirmView.as_view(),
        name="assignment_confirm",
    ),
]
