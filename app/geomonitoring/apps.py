from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class GeomonitoringConfig(AppConfig):
    """Configuration for the geospatial compliance and NDVI monitoring app."""

    name = "geomonitoring"
    verbose_name = _("Monitoramento Geoespacial")
