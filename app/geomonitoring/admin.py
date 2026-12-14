from django.contrib import admin
from django.contrib.gis.admin import GISModelAdmin

from geomonitoring.models import (
    ComplianceCheck,
    FieldPlot,
    NdviObservation,
    ReferenceGeoLayerPolygon,
)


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


@admin.register(ReferenceGeoLayerPolygon)
class ReferenceGeoLayerPolygonAdmin(GISModelAdmin):
    """Admin interface for official reference layer polygons (IBAMA, PRODES, CAR, FUNAI, ICMBio)."""

    list_display = (
        "layer",
        "external_id",
        "name",
        "state_uf",
        "reference_date",
        "is_active",
        "synced_at",
    )
    list_filter = ("layer", "is_active", "state_uf")
    search_fields = ("external_id", "name")
    readonly_fields = ("synced_at", "created_at")


@admin.register(ComplianceCheck)
class ComplianceCheckAdmin(GISModelAdmin):
    """Admin interface for socio-environmental compliance check snapshots."""

    list_display = (
        "id",
        "field_plot",
        "origin",
        "status",
        "checked_area_ha",
        "ibama_overlap_ha",
        "prodes_overlap_ha",
        "checked_at",
    )
    list_filter = ("status", "origin")
    search_fields = ("field_plot__name", "checked_by__username")
    readonly_fields = ("checked_at",)
    raw_id_fields = ("field_plot", "checked_by")


@admin.register(NdviObservation)
class NdviObservationAdmin(admin.ModelAdmin):
    """Admin interface for satellite NDVI time-series observations."""

    list_display = (
        "field_plot",
        "acquired_date",
        "satellite",
        "source",
        "ndvi_mean",
        "cloud_cover_pct",
        "collected_at",
    )
    list_filter = ("satellite", "source", "acquired_date")
    search_fields = ("field_plot__name", "scene_id")
    readonly_fields = ("collected_at",)
    raw_id_fields = ("field_plot",)
