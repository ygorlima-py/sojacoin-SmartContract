"""Domain exceptions for the geomonitoring app."""


class GeomonitoringError(Exception):
    """Base exception raised by geomonitoring domain services."""

    def __init__(self, message: str, *, code: str = "geomonitoring_error") -> None:
        self.message = message
        self.code = code
        super().__init__(message)


class GeoImportError(GeomonitoringError):
    """Raised when an uploaded geospatial file or GeoJSON payload cannot be parsed safely."""

    def __init__(self, message: str, *, code: str = "invalid_geo_file") -> None:
        super().__init__(message, code=code)


class FarmPropertyError(GeomonitoringError):
    """Raised when a FarmProperty operation violates domain validation or integrity rules."""

    def __init__(self, message: str, *, code: str = "invalid_farm_property") -> None:
        super().__init__(message, code=code)


class FieldPlotError(GeomonitoringError):
    """Raised when a FieldPlot operation violates domain validation or batch constraints."""

    def __init__(self, message: str, *, code: str = "invalid_field_plot") -> None:
        super().__init__(message, code=code)


class GeoLayerClientError(GeomonitoringError):
    """Base exception raised when fetching public reference geospatial layers fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "geo_layer_client_error",
        layer: str = "",
        status_code: int | None = None,
    ) -> None:
        self.layer = layer
        self.status_code = status_code
        super().__init__(message, code=code)


class GeoLayerUnavailableError(GeoLayerClientError):
    """Raised when a public GeoServer/API times out or returns transient 429/5xx after retries."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "geo_layer_unavailable",
        layer: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message, code=code, layer=layer, status_code=status_code)


class GeoLayerRequestError(GeoLayerClientError):
    """Raised for non-retryable client mistakes (e.g. missing required filter or HTTP 400/403/404)."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "geo_layer_request_error",
        layer: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message, code=code, layer=layer, status_code=status_code)


class GeoLayerPayloadError(GeoLayerClientError):
    """Raised when a remote geospatial API returns malformed JSON, XML errors, or invalid schema."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "geo_layer_payload_error",
        layer: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message, code=code, layer=layer, status_code=status_code)
