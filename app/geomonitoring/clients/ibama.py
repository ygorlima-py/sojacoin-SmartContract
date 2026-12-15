"""Concrete client for IBAMA environmental embargo areas (`ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO`)."""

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

DEFAULT_IBAMA_WFS_URL = "https://pamgia.ibama.gov.br/geoservicos/ows"
DEFAULT_IBAMA_WFS_LAYER = "publica:vw_brasil_adm_embargo_a"


class IbamaEmbargoClient(BaseWfsGeoServerClient):
    """Fetch IBAMA embargo polygons from a configured WFS/GeoJSON endpoint."""

    layer_type = ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO

    def __init__(self, config: GeoClientConfig | None = None, **kwargs) -> None:
        resolved_config = config or GeoClientConfig(
            base_url=getattr(settings, "GEOMONITORING_IBAMA_WFS_URL", DEFAULT_IBAMA_WFS_URL),
            verify_ssl=bool(getattr(settings, "GEOMONITORING_GOV_SSL_VERIFY", True)),
        )
        self.type_name = getattr(settings, "GEOMONITORING_IBAMA_WFS_LAYER", DEFAULT_IBAMA_WFS_LAYER)
        super().__init__(resolved_config, **kwargs)

    def _get_layer_specs(self, query: GeoLayerQuery) -> tuple[WfsLayerSpec, ...]:
        return (
            WfsLayerSpec(
                type_name=self.type_name,
                wfs_version="1.1.0",
                uf_filter_field="sig_uf",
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
            ("num_tad", "nu_tad", "seq_tad", "cod_embargo", "id_embargo", "fid", "id"),
            max_length=128,
        ) or str(feature.id or "").strip()[:128]
        if not external_id:
            return None

        name = first_non_empty_str(
            props,
            ("nom_pessoa", "nome_embargado", "autuado", "des_localizacao", "num_tad"),
            max_length=255,
        )
        state_uf = normalize_uf_value(
            props,
            ("sig_uf", "uf_sigla", "uf", "sg_uf"),
            fallback=query.state_uf or "",
        )
        ref_date = parse_flexible_date(
            props,
            ("dat_embargo", "data_embargo", "dt_embargo", "dat_alteracao"),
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
