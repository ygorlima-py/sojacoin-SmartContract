"""URL routes for company participant management."""

from django.urls import path

from . import views


app_name = "participants"

urlpatterns = [
    path("<int:company_id>/", views.ParticipantListView.as_view(), name="list"),
    path("<int:company_id>/new/", views.ParticipantCreateView.as_view(), name="create"),
    path(
        "<int:company_id>/<int:participant_id>/link-unit/",
        views.ParticipantLinkUnitView.as_view(),
        name="link_unit",
    ),
    path(
        "<int:company_id>/<int:participant_id>/",
        views.ParticipantDetailView.as_view(),
        name="detail",
    ),
    path(
        "<int:company_id>/<int:participant_id>/edit/",
        views.ParticipantUpdateView.as_view(),
        name="update",
    ),
]
