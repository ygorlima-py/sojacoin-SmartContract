from django.urls import include, path

from . import views

app_name = "companies"

urlpatterns = [
    path(
        "invitations/<str:token>/",
        views.CompanyInvitationAcceptView.as_view(),
        name="invitation_accept",
    ),
    path("", views.CompanyListView.as_view(), name="list"),
    path("new/", views.CompanyCreateView.as_view(), name="create"),
    path(
        "<int:company_id>/select/",
        views.CompanySelectView.as_view(),
        name="select",
    ),
    path(
        "<int:company_id>/edit/",
        views.CompanyUpdateView.as_view(),
        name="edit",
    ),
    path(
        "<int:company_id>/migrate/",
        views.CompanyMigrateToBusinessView.as_view(),
        name="migrate_to_business",
    ),
    path(
        "<int:company_id>/members/",
        views.MemberListView.as_view(),
        name="member_list",
    ),
    path(
        "<int:company_id>/members/new/",
        views.MemberCreateView.as_view(),
        name="member_new",
    ),
    path(
        "<int:company_id>/members/transfer/",
        views.PortfolioTransferView.as_view(),
        name="portfolio_transfer",
    ),
    path(
        "<int:company_id>/invitations/<int:invitation_id>/resend/",
        views.CompanyInvitationResendView.as_view(),
        name="invitation_resend",
    ),
    path(
        "<int:company_id>/members/<int:membership_id>/roles/new/",
        views.MemberRoleCreateView.as_view(),
        name="member_role_new",
    ),
    path(
        "<int:company_id>/members/<int:membership_id>/roles/<int:role_id>/revoke/",
        views.MemberRoleRevokeView.as_view(),
        name="member_role_revoke",
    ),
    path(
        "<int:company_id>/members/<int:membership_id>/units/<int:unit_id>/access/",
        views.MemberUnitAccessUpdateView.as_view(),
        name="member_unit_access",
    ),
    path(
        "<int:company_id>/members/<int:membership_id>/deactivate/",
        views.MemberDeactivateView.as_view(),
        name="member_deactivate",
    ),
    path(
        "<int:company_id>/members/<int:membership_id>/reactivate/",
        views.MemberReactivateView.as_view(),
        name="member_reactivate",
    ),
    path(
        "<int:company_id>/members/<int:membership_id>/",
        views.MemberDetailView.as_view(),
        name="member_detail",
    ),
    path(
        "<int:company_id>/history/",
        views.AccessHistoryListView.as_view(),
        name="history",
    ),
    path(
        "<int:company_id>/units/",
        views.UnitListView.as_view(),
        name="unit_list",
    ),
    path(
        "<int:company_id>/units/new/",
        views.UnitCreateView.as_view(),
        name="unit_new",
    ),
    path(
        "<int:company_id>/units/<int:unit_id>/edit/",
        views.UnitUpdateView.as_view(),
        name="unit_edit",
    ),
    path(
        "<int:company_id>/units/<int:unit_id>/",
        views.UnitDetailView.as_view(),
        name="unit_detail",
    ),
    path("<int:company_id>/", views.CompanyDetailView.as_view(), name="detail"),
]
