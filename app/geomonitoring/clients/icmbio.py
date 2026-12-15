"""Concrete client for ICMBio federal conservation units (`LayerType.CONSERVATION_UNIT`)."""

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

DEFAULT_ICMBIO_WFS_URL = "https://geoservicos.inde.gov.br/geoserver/ICMBio/ows"
DEFAULT_ICMBIO_WFS_LAYER = "ICMBio:limiteucsfederais_a"


class IcmbioConservationUnitClient(BaseWfsGeoServerClient):
    """Fetch official ICMBio federal conservation unit polygons via INDE WFS."""

    layer_type = ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT

    def __init__(self, config: GeoClientConfig | None = None, **kwargs) -> None:
        resolved_config = config or GeoClientConfig(
            base_url=getattr(settings, "GEOMONITORING_ICMBIO_WFS_URL", DEFAULT_ICMBIO_WFS_URL),
            verify_ssl=bool(getattr(settings, "GEOMONITORING_GOV_SSL_VERIFY", True)),
        )
        self.type_name = getattr(settings, "GEOMONITORING_ICMBIO_WFS_LAYER", DEFAULT_ICMBIO_WFS_LAYER)
        super().__init__(resolved_config, **kwargs)

    def _get_layer_specs(self, query: GeoLayerQuery) -> tuple[WfsLayerSpec, ...]:
        return (
            WfsLayerSpec(
                type_name=self.type_name,
                wfs_version="2.0.0",
                uf_filter_field="uf",
            ),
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
        external_id = first_non_empty_str(
            props,
            ("cnuc", "id", "ogc_fid"),
            max_length=128,
        ) or str(feature.id or "").strip()[:128]
        if not external_id:
            return None

        name = first_non_empty_str(
            props,
            ("nomeuc", "categoria_", "sigla_cate"),
            max_length=255,
        )
        state_uf = normalize_uf_value(
            props,
            ("uf", "uf_sigla"),
            fallback=query.state_uf or "",
        )
        ref_date = parse_flexible_date(
            props,
            ("data_atualizacao",),
            year_keys=("criacaoano",),
        )

        return NormalizedReferencePolygon(
            layer=self.layer_type,
            external_id=external_id,
            name=name,
            state_uf=state_uf,
            reference_date=ref_date,
            geom=geom,
            attributes_json=dict(props),
        )
