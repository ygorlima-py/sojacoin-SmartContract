"""Company-scoped routes for the operational dashboard."""

from django.urls import path

from .views import CompanyHomeView, WalletOnboardingView


app_name = "dashboard"

urlpatterns = [
    path(
        "<int:company_id>/wallet-onboarding/",
        WalletOnboardingView.as_view(),
        name="wallet_onboarding",
    ),
    path("<int:company_id>/", CompanyHomeView.as_view(), name="home"),
]
