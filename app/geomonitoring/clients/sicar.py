"""Concrete client for SICAR/CAR rural property polygons (`LayerType.CAR`)."""

from django.conf import settings

from geomonitoring.clients.wfs import (
    BaseWfsGeoServerClient,
    WfsLayerSpec,
    first_non_empty_str,
    normalize_uf_value,
    parse_flexible_date,
)
from geomonitoring.exceptions import GeoLayerRequestError
from geomonitoring.models import ReferenceGeoLayerPolygon
from geomonitoring.types import (
    ExternalWfsFeatureSchema,
    GeoClientConfig,
    GeoLayerQuery,
    NormalizedReferencePolygon,
)

DEFAULT_SICAR_WFS_URL = "https://geoserver.car.gov.br/geoserver/sicar/ows"
DEFAULT_SICAR_LAYER_TEMPLATE = "sicar:sicar_imoveis_{uf}"


class SicarCarClient(BaseWfsGeoServerClient):
    """Fetch SICAR/CAR rural property polygons per Brazilian UF.

    Requires `query.state_uf` because SICAR publishes separate WFS layers per state
    (`sicar:sicar_imoveis_<uf>`) and blocks national unpartitioned queries.
    """

    layer_type = ReferenceGeoLayerPolygon.LayerType.CAR

    def __init__(self, config: GeoClientConfig | None = None, **kwargs) -> None:
        resolved_config = config or GeoClientConfig(
            base_url=getattr(settings, "GEOMONITORING_SICAR_WFS_URL", DEFAULT_SICAR_WFS_URL),
            # SICAR GeoServer passes CA validation once OpenSSL permits legacy TLS ciphers (@SECLEVEL=1).
            verify_ssl=bool(getattr(settings, "GEOMONITORING_SICAR_SSL_VERIFY", True)),
            allow_legacy_tls=bool(getattr(settings, "GEOMONITORING_SICAR_ALLOW_LEGACY_TLS", True)),
        )
        self.layer_template = getattr(
            settings,
            "GEOMONITORING_SICAR_WFS_LAYER_TEMPLATE",
            DEFAULT_SICAR_LAYER_TEMPLATE,
        )
        super().__init__(resolved_config, **kwargs)

    def _validate_agency_query(self, query: GeoLayerQuery) -> None:
        if not query.state_uf:
            raise GeoLayerRequestError(
                "A consulta ao SICAR/CAR exige `state_uf` (ex.: MT, GO, PR) devido ao volume estadual.",
                code="state_uf_required",
                layer=self.layer_type,
            )

    def _get_layer_specs(self, query: GeoLayerQuery) -> tuple[WfsLayerSpec, ...]:
        uf_lower = (query.state_uf or "").lower()
        return (
            WfsLayerSpec(
                type_name=self.layer_template.format(uf=uf_lower),
                wfs_version="2.0.0",
                # State isolation is already encoded in the layer name; leave uf_filter_field empty.
                uf_filter_field=None,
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
            ("cod_imovel", "idt_imovel", "id"),
            max_length=128,
        ) or str(feature.id or "").strip()[:128]
        if not external_id:
            return None

        status_label = first_non_empty_str(props, ("condicao", "ind_status", "situacao"), max_length=80)
        name = first_non_empty_str(props, ("nom_imovel", "nome_imovel", "municipio"), max_length=200)
        if not name:
            name = f"CAR {external_id}" + (f" ({status_label})" if status_label else "")

        state_uf = normalize_uf_value(
            props,
            ("uf", "cod_estado", "sigla_uf"),
            fallback=query.state_uf or external_id[:2],
        )
        ref_date = parse_flexible_date(
            props,
            ("dat_criacao", "dat_atualizacao", "dt_cadastro"),
        )

        return NormalizedReferencePolygon(
            layer=self.layer_type,
            external_id=external_id,
            name=name[:255],
            state_uf=state_uf,
            reference_date=ref_date,
            geom=geom,
            attributes_json=dict(props),
        )
