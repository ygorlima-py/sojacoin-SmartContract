"""URL routes for company-scoped Barter views."""

from django.urls import path

from barter.views import (
    BarterOrderCreateView,
    BarterOrderDetailView,
    BarterOrderListView,
    CPRCreateView,
    CPRDetailView,
    CPRListView,
    TradingContractCreateView,
    TradingContractDetailView,
    TradingContractListView,
)

app_name = "barter"

urlpatterns = [
    path(
        "company/<int:company_id>/orders/",
        BarterOrderListView.as_view(),
        name="orders_list",
    ),
    path(
        "company/<int:company_id>/orders/new/",
        BarterOrderCreateView.as_view(),
        name="order_create",
    ),
    path(
        "company/<int:company_id>/orders/<int:order_id>/",
        BarterOrderDetailView.as_view(),
        name="order_detail",
    ),
    path(
        "company/<int:company_id>/contracts/",
        TradingContractListView.as_view(),
        name="contracts_list",
    ),
    path(
        "company/<int:company_id>/contracts/new/",
        TradingContractCreateView.as_view(),
        name="contract_create",
    ),
    path(
        "company/<int:company_id>/contracts/<int:contract_id>/",
        TradingContractDetailView.as_view(),
        name="contract_detail",
    ),
    path(
        "company/<int:company_id>/cprs/",
        CPRListView.as_view(),
        name="cprs_list",
    ),
    path(
        "company/<int:company_id>/cprs/new/",
        CPRCreateView.as_view(),
        name="cpr_create",
    ),
    path(
        "company/<int:company_id>/cprs/<int:cpr_id>/",
        CPRDetailView.as_view(),
        name="cpr_detail",
    ),
]
