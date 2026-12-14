"""Concrete client for INPE/TerraBrasilis PRODES deforestation layers (`LayerType.PRODES`)."""

from django.conf import settings

from geomonitoring.clients.wfs import (
    BaseWfsGeoServerClient,
    WfsLayerSpec,
    first_non_empty_str,
    normalize_uf_value,
    parse_flexible_date,
)
from geomonitoring.models import ReferenceGeoLayerPolygon
from geomonitoring.types import (
    ExternalWfsFeatureSchema,
    GeoClientConfig,
    GeoLayerQuery,
    NormalizedReferencePolygon,
)

DEFAULT_PRODES_WFS_URL = "https://terrabrasilis.dpi.inpe.br/geoserver/ows"
DEFAULT_PRODES_WFS_LAYERS: tuple[str, ...] = (
    "prodes-cerrado-nb:yearly_deforestation",
    "prodes-amazon-nb:yearly_deforestation_biome",
)


class ProdesDeforestationClient(BaseWfsGeoServerClient):
    """Fetch PRODES annual deforestation polygons from INPE TerraBrasilis GeoServer."""

    layer_type = ReferenceGeoLayerPolygon.LayerType.PRODES

    def __init__(self, config: GeoClientConfig | None = None, **kwargs) -> None:
        resolved_config = config or GeoClientConfig(
            base_url=getattr(settings, "GEOMONITORING_PRODES_WFS_URL", DEFAULT_PRODES_WFS_URL),
            timeout_seconds=float(getattr(settings, "GEOMONITORING_PRODES_TIMEOUT_SECONDS", 60.0)),
            verify_ssl=bool(getattr(settings, "GEOMONITORING_GOV_SSL_VERIFY", True)),
        )
        configured_layers = getattr(
            settings,
            "GEOMONITORING_PRODES_WFS_LAYERS",
            DEFAULT_PRODES_WFS_LAYERS,
        )
        self.type_names = tuple(configured_layers)
        super().__init__(resolved_config, **kwargs)

    def _get_layer_specs(self, query: GeoLayerQuery) -> tuple[WfsLayerSpec, ...]:
        return tuple(
            WfsLayerSpec(
                type_name=layer_name,
                wfs_version="2.0.0",
                uf_filter_field="state",
            )
            for layer_name in self.type_names
        )

    def _parse_feature(
        self,
        feature: ExternalWfsFeatureSchema,
        spec: WfsLayerSpec,
        query: GeoLayerQuery,
    ) -> NormalizedReferencePolygon | None:
        geom = self._geometry_to_multipolygon(feature)
        if geom is None:
            return None

        props = feature.properties or {}
        raw_id = first_non_empty_str(
            props,
            ("uuid", "fid", "gid", "id"),
            max_length=100,
        ) or str(feature.id or "").strip()[:100]
        if not raw_id:
            return None

        biome_prefix = spec.type_name.split(":", maxsplit=1)[0]
        external_id = f"{biome_prefix}:{raw_id}"[:128]
        name = first_non_empty_str(
            props,
            ("class_name", "main_class", "path_row"),
            max_length=255,
        )
        state_uf = normalize_uf_value(
            props,
            ("state", "uf", "sigla_uf"),
            fallback=query.state_uf or "",
        )
        ref_date = parse_flexible_date(
            props,
            ("image_date", "pub_date", "update_at"),
            year_keys=("year", "publish_year"),
        )

        return NormalizedReferencePolygon(
            layer=self.layer_type,
            external_id=external_id,
            name=name,
            state_uf=state_uf,
            reference_date=ref_date,
            geom=geom,
            attributes_json={**props, "_source_layer": spec.type_name},
        )
