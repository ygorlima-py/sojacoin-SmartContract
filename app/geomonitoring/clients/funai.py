"""Concrete client for FUNAI indigenous land polygons (`LayerType.INDIGENOUS_LAND`)."""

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

DEFAULT_FUNAI_WFS_URL = "https://geoserver.funai.gov.br/geoserver/Funai/ows"
DEFAULT_FUNAI_WFS_LAYER = "Funai:tis_poligonais"


class FunaiIndigenousLandClient(BaseWfsGeoServerClient):
    """Fetch official FUNAI indigenous land polygons via WFS."""

    layer_type = ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND

    def __init__(self, config: GeoClientConfig | None = None, **kwargs) -> None:
        resolved_config = config or GeoClientConfig(
            base_url=getattr(settings, "GEOMONITORING_FUNAI_WFS_URL", DEFAULT_FUNAI_WFS_URL),
            # FUNAI's GeoServer omits an ICP-Brasil intermediate certificate on its TLS chain.
            verify_ssl=bool(getattr(settings, "GEOMONITORING_FUNAI_SSL_VERIFY", False)),
            allow_legacy_tls=bool(getattr(settings, "GEOMONITORING_FUNAI_ALLOW_LEGACY_TLS", True)),
        )
        self.type_name = getattr(settings, "GEOMONITORING_FUNAI_WFS_LAYER", DEFAULT_FUNAI_WFS_LAYER)
        super().__init__(resolved_config, **kwargs)

    def _get_layer_specs(self, query: GeoLayerQuery) -> tuple[WfsLayerSpec, ...]:
        return (
            WfsLayerSpec(
                type_name=self.type_name,
                wfs_version="1.0.0",
                uf_filter_field="uf_sigla",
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
            ("terrai_codigo", "gid", "id"),
            max_length=128,
        ) or str(feature.id or "").strip()[:128]
        if not external_id:
            return None

        name = first_non_empty_str(
            props,
            ("terrai_nome", "etnia_nome"),
            max_length=255,
        )
        state_uf = normalize_uf_value(
            props,
            ("uf_sigla", "uf"),
            fallback=query.state_uf or "",
        )
        ref_date = parse_flexible_date(
            props,
            ("data_atualizacao",),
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
