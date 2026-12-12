"""Routes for the redemptions (token burn and physical withdrawal) module."""

from django.urls import path

from . import views


app_name = "redemptions"

urlpatterns = [
    path("<int:company_id>/", views.RedemptionListView.as_view(), name="list"),
    path("<int:company_id>/new/", views.RedemptionCreateView.as_view(), name="create"),
    path("<int:company_id>/<int:redemption_id>/", views.RedemptionDetailView.as_view(), name="detail"),
    path(
        "<int:company_id>/<int:redemption_id>/link/regenerate/",
        views.RedemptionRegenerateLinkView.as_view(),
        name="regenerate_link",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/link/email/",
        views.RedemptionSendLinkEmailView.as_view(),
        name="send_link_email",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/cancel/",
        views.RedemptionLocalCancelView.as_view(),
        name="cancel_local",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/authorize/prepare/",
        views.RedemptionAuthorizePrepareView.as_view(),
        name="authorize_prepare",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/cancel/prepare/",
        views.RedemptionCancelPrepareView.as_view(),
        name="cancel_prepare",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/complete/prepare/",
        views.RedemptionCompletePrepareView.as_view(),
        name="complete_prepare",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/attempts/<int:attempt_id>/<str:action_kind>/started/",
        views.RedemptionOperatorAttemptStartedView.as_view(),
        name="operator_attempt_started",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/attempts/<int:attempt_id>/<str:action_kind>/rejected/",
        views.RedemptionOperatorAttemptRejectedView.as_view(),
        name="operator_attempt_rejected",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/attempts/<int:attempt_id>/<str:action_kind>/hash/",
        views.RedemptionOperatorAttemptHashView.as_view(),
        name="operator_attempt_hash",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/attempts/<int:attempt_id>/<str:action_kind>/confirm/",
        views.RedemptionOperatorAttemptConfirmView.as_view(),
        name="operator_attempt_confirm",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/documents/ocr/",
        views.RedemptionDocumentOCRView.as_view(),
        name="document_ocr",
    ),
    path(
        "<int:company_id>/<int:redemption_id>/documents/<int:document_id>/",
        views.RedemptionDocumentFileView.as_view(),
        name="document_file",
    ),
    path(
        "request/<str:token>/",
        views.RedemptionParticipantRequestView.as_view(),
        name="participant_request",
    ),
    path(
        "request/<str:token>/prepare/",
        views.RedemptionParticipantRequestPrepareView.as_view(),
        name="participant_request_prepare",
    ),
    path(
        "request/<str:token>/attempts/<int:attempt_id>/started/",
        views.RedemptionParticipantRequestStartedView.as_view(),
        name="participant_request_started",
    ),
    path(
        "request/<str:token>/attempts/<int:attempt_id>/rejected/",
        views.RedemptionParticipantRequestRejectedView.as_view(),
        name="participant_request_rejected",
    ),
    path(
        "request/<str:token>/attempts/<int:attempt_id>/hash/",
        views.RedemptionParticipantRequestHashView.as_view(),
        name="participant_request_hash",
    ),
    path(
        "request/<str:token>/attempts/<int:attempt_id>/confirm/",
        views.RedemptionParticipantRequestConfirmView.as_view(),
        name="participant_request_confirm",
    ),
    path(
        "cancel-request/<str:token>/",
        views.RedemptionParticipantCancelView.as_view(),
        name="participant_cancel",
    ),
    path(
        "cancel-request/<str:token>/prepare/",
        views.RedemptionParticipantCancelPrepareView.as_view(),
        name="participant_cancel_prepare",
    ),
    path(
        "cancel-request/<str:token>/attempts/<int:attempt_id>/started/",
        views.RedemptionParticipantCancelStartedView.as_view(),
        name="participant_cancel_started",
    ),
    path(
        "cancel-request/<str:token>/attempts/<int:attempt_id>/rejected/",
        views.RedemptionParticipantCancelRejectedView.as_view(),
        name="participant_cancel_rejected",
    ),
    path(
        "cancel-request/<str:token>/attempts/<int:attempt_id>/hash/",
        views.RedemptionParticipantCancelHashView.as_view(),
        name="participant_cancel_hash",
    ),
    path(
        "cancel-request/<str:token>/attempts/<int:attempt_id>/confirm/",
        views.RedemptionParticipantCancelConfirmView.as_view(),
        name="participant_cancel_confirm",
    ),
]
