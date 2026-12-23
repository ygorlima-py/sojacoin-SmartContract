"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView
from django.views.i18n import JavaScriptCatalog

urlpatterns = [
    path('', RedirectView.as_view(pattern_name='companies:list', permanent=False), name='home'),
    path('admin/', admin.site.urls),
    path('i18n/', include('django.conf.urls.i18n')),
    path('jsi18n/', JavaScriptCatalog.as_view(), name='javascript-catalog'),
    path('accounts/', include('accounts.urls')),
    path('companies/', include('companies.urls')),
    path('participants/', include('participants.urls')),
    path('receipts/', include('receipts.urls')),
    path('issuance/', include('issuance_batches.urls')),
    path('dashboard/', include('dashboard.urls')),
    path('redemptions/', include('redemptions.urls')),
    path('geomonitoring/', include('geomonitoring.urls')),
    path('barter/', include('barter.urls')),
    path('integrations/', include('integrations.urls')),
]
