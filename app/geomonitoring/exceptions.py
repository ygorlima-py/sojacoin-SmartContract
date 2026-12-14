"""Domain exceptions for the geomonitoring app."""


class GeomonitoringError(Exception):
    """Base exception raised by geomonitoring domain services."""


class GeoImportError(GeomonitoringError):
    """Raised when an uploaded geospatial file or GeoJSON payload cannot be parsed safely."""

    def __init__(self, message: str, *, code: str = "invalid_geo_file") -> None:
        self.message = message
        self.code = code
        super().__init__(message)
