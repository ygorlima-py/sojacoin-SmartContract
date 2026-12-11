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
]
