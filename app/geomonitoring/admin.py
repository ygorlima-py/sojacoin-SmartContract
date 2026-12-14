from django.contrib import admin
from django.contrib.gis.admin import GISModelAdmin

from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    NdviObservation,
    ReferenceGeoLayerPolygon,
)


@admin.register(FarmProperty)
class FarmPropertyAdmin(GISModelAdmin):
    """Admin interface for rural farm properties (name, producer, IE, CAR, coordinate, municipality/UF)."""

    list_display = (
        "name",
        "producer_name",
        "state_registration",
        "car_code",
        "car_status",
        "municipality",
        "state_uf",
        "created_by",
        "company",
        "participant",
    )
    list_filter = ("car_status", "state_uf", "company")
    search_fields = (
        "name",
        "producer_name",
        "state_registration",
        "car_code",
        "municipality",
    )
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("created_by", "company", "participant")


@admin.register(FieldPlot)
class FieldPlotAdmin(GISModelAdmin):
    """Admin interface for FieldPlot with interactive OpenStreetMap geometry widget."""

    list_display = (
        "name",
        "farm_property",
        "created_by",
        "crop_season",
        "source_format",
        "area_ha",
        "is_monitoring_active",
        "created_at",
    )
    list_filter = ("source_format", "is_monitoring_active")
    search_fields = ("name", "crop_season", "farm_property__name", "created_by__username")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("created_by", "farm_property")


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
        "created_at",
        "updated_at",
    )
    list_filter = ("layer", "is_active", "state_uf")
    search_fields = ("external_id", "name")
    readonly_fields = ("created_at", "updated_at")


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
        "created_at",
    )
    list_filter = ("status", "origin")
    search_fields = ("field_plot__name", "checked_by__username")
    readonly_fields = ("created_at", "updated_at")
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
        "created_at",
    )
    list_filter = ("satellite", "source", "acquired_date")
    search_fields = ("field_plot__name", "scene_id")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("field_plot",)
