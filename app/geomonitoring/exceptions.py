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
