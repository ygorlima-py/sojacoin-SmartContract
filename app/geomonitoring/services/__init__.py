"""Domain services for farms, plot ingestion/CRUD, compliance checks, and NDVI collection."""

from geomonitoring.services.compliance import (
    build_compliance_overlaps_geojson,
    check_polygon_compliance,
    run_plot_compliance_check,
)
from geomonitoring.services.farms import (
    create_farm_property,
    delete_farm_property,
    update_farm_property,
)
from geomonitoring.services.geo_import import (
    iter_geo_file_batches,
    parse_geo_file,
    parse_geojson_payload,
)
from geomonitoring.services.layer_sync import (
    import_reference_layer_from_file,
    resolve_sync_target_ufs,
    sync_all_reference_layers,
    sync_geo_layer,
    upsert_reference_polygons,
)
from geomonitoring.services.plots import (
    create_field_plots_from_geojson,
    delete_field_plot,
    import_field_plots_from_file,
    set_plot_monitoring_active,
    update_field_plot,
)
from geomonitoring.services.presentation import (
    get_erp_farm_detail,
    get_erp_monitoring_dashboard,
    get_erp_plot_detail,
    get_participant_farms_summary,
    serialize_farm_points_to_geojson,
    serialize_plots_to_geojson,
)

__all__ = [
    "build_compliance_overlaps_geojson",
    "check_polygon_compliance",
    "create_farm_property",
    "create_field_plots_from_geojson",
    "delete_farm_property",
    "delete_field_plot",
    "get_erp_farm_detail",
    "get_erp_monitoring_dashboard",
    "get_erp_plot_detail",
    "get_participant_farms_summary",
    "import_field_plots_from_file",
    "import_reference_layer_from_file",
    "iter_geo_file_batches",
    "parse_geo_file",
    "parse_geojson_payload",
    "resolve_sync_target_ufs",
    "run_plot_compliance_check",
    "serialize_farm_points_to_geojson",
    "serialize_plots_to_geojson",
    "set_plot_monitoring_active",
    "sync_all_reference_layers",
    "sync_geo_layer",
    "update_farm_property",
    "update_field_plot",
    "upsert_reference_polygons",
]
