from django.contrib import admin
from django.contrib.gis.admin import GISModelAdmin

from geomonitoring.models import FieldPlot


@admin.register(FieldPlot)
class FieldPlotAdmin(GISModelAdmin):
    """Admin interface for FieldPlot with interactive OpenStreetMap geometry widget."""

    list_display = (
        "name",
        "owner_user",
        "company",
        "participant",
        "crop_season",
        "source_format",
        "area_ha",
        "is_monitoring_active",
        "created_at",
    )
    list_filter = ("source_format", "is_monitoring_active", "company")
    search_fields = ("name", "crop_season", "owner_user__username", "owner_user__email")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("owner_user", "company", "participant")
