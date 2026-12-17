from django.contrib import admin
from django.contrib.gis.admin import GISModelAdmin

from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotInsight,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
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
        "source_format",
        "area_ha",
        "is_monitoring_active",
        "created_at",
    )
    list_filter = ("source_format", "is_monitoring_active")
    search_fields = ("name", "farm_property__name", "created_by__username")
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


@admin.register(PlotOpticalObservation)
class PlotOpticalObservationAdmin(admin.ModelAdmin):
    """Admin interface for weekly Sentinel-2 optical observations."""

    list_display = (
        "field_plot",
        "observed_at",
        "satellite",
        "source",
        "valid_pixel_pct",
        "ndvi_mean",
        "ndre_mean",
        "evi_mean",
        "ndmi_mean",
        "created_at",
    )
    list_filter = ("satellite", "source", "observed_at")
    search_fields = ("field_plot__name", "scene_id")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("field_plot",)


@admin.register(PlotSarObservation)
class PlotSarObservationAdmin(admin.ModelAdmin):
    """Admin interface for Sentinel-1 SAR backscatter observations."""

    list_display = (
        "field_plot",
        "observed_at",
        "orbit_pass",
        "relative_orbit_number",
        "vv_db",
        "vh_db",
        "vh_vv_diff_db",
        "dp_rvi",
        "created_at",
    )
    list_filter = ("orbit_pass", "source", "observed_at")
    search_fields = ("field_plot__name", "scene_id")
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("field_plot",)


@admin.register(PlotLandUseHistory)
class PlotLandUseHistoryAdmin(admin.ModelAdmin):
    """Admin interface for annual MapBiomas land-use history and EUDR alerts."""

    list_display = (
        "field_plot",
        "mapbiomas_collection",
        "year",
        "total_area_ha",
        "native_veg_pct",
        "agriculture_pct",
        "pasture_pct",
        "eudr_conversion_alert",
    )
    list_filter = ("mapbiomas_collection", "year", "eudr_conversion_alert")
    search_fields = ("field_plot__name",)
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("field_plot",)


@admin.register(PlotInsight)
class PlotInsightAdmin(admin.ModelAdmin):
    """Admin interface for precomputed per-plot agronomic and compliance insights."""

    list_display = (
        "field_plot",
        "coverage_stage",
        "alert_level",
        "latest_observed_at",
        "latest_ndvi",
        "latest_ndmi",
        "compliance_status",
        "eudr_alert",
        "computed_at",
    )
    list_filter = ("coverage_stage", "alert_level", "compliance_status", "eudr_alert")
    search_fields = ("field_plot__name",)
    readonly_fields = ("created_at", "updated_at")
    raw_id_fields = ("field_plot",)
