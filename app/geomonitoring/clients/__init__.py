"""External geospatial data clients and provider registry for public Brazilian layers."""

from typing import Any

from geomonitoring.clients.base import BaseGeoLayerClient, GeoLayerProvider
from geomonitoring.clients.funai import FunaiIndigenousLandClient
from geomonitoring.clients.ibama import IbamaEmbargoClient
from geomonitoring.clients.icmbio import IcmbioConservationUnitClient
from geomonitoring.clients.prodes import ProdesDeforestationClient
from geomonitoring.clients.sicar import SicarCarClient
from geomonitoring.exceptions import GeoLayerRequestError
from geomonitoring.models import ReferenceGeoLayerPolygon

CLIENT_REGISTRY: dict[str, type[BaseGeoLayerClient]] = {
    ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO: IbamaEmbargoClient,
    ReferenceGeoLayerPolygon.LayerType.PRODES: ProdesDeforestationClient,
    ReferenceGeoLayerPolygon.LayerType.CAR: SicarCarClient,
    ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND: FunaiIndigenousLandClient,
    ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT: IcmbioConservationUnitClient,
}


def get_geo_layer_client(layer_type: str, **client_kwargs: Any) -> GeoLayerProvider:
    """Instantiate the concrete `GeoLayerProvider` matching `layer_type`."""
    client_cls = CLIENT_REGISTRY.get(layer_type)
    if client_cls is None:
        raise GeoLayerRequestError(
            f"Camada de referência desconhecida: '{layer_type}'.",
            code="unknown_layer_type",
            layer=layer_type,
        )
    return client_cls(**client_kwargs)


__all__ = [
    "BaseGeoLayerClient",
    "CLIENT_REGISTRY",
    "FunaiIndigenousLandClient",
    "GeoLayerProvider",
    "IbamaEmbargoClient",
    "IcmbioConservationUnitClient",
    "ProdesDeforestationClient",
    "SicarCarClient",
    "get_geo_layer_client",
]
