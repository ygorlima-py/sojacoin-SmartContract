"""Abstract contracts (`Protocol` and `ABC`) for external geospatial data providers."""

from abc import ABC, abstractmethod
from collections.abc import Callable
import random
import ssl
import time
from typing import Any, Protocol, runtime_checkable

import httpx

from geomonitoring.exceptions import (
    GeoLayerRequestError,
    GeoLayerUnavailableError,
)
from geomonitoring.types import GeoClientConfig, GeoLayerQuery, NormalizedReferencePolygon

TRANSIENT_HTTP_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


@runtime_checkable
class GeoLayerProvider(Protocol):
    """Structural contract consumed by sync services and tests to fetch public polygons."""

    layer_type: str

    def fetch_polygons(
        self,
        query: GeoLayerQuery | None = None,
    ) -> list[NormalizedReferencePolygon]:
        """Fetch and normalize polygon records matching `query` from the external source."""


class BaseGeoLayerClient(ABC):
    """Abstract base client providing `httpx` pooling, retry/backoff, and typed error mapping."""

    layer_type: str = ""

    def __init__(
        self,
        config: GeoClientConfig,
        *,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._sleep = sleep_fn
        self._owns_client = http_client is None
        self._client = http_client or self._build_http_client(config, transport=transport)

    def __enter__(self) -> "BaseGeoLayerClient":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the owned `httpx.Client` if it was created by this instance."""
        if self._owns_client:
            self._client.close()

    @abstractmethod
    def fetch_polygons(
        self,
        query: GeoLayerQuery | None = None,
    ) -> list[NormalizedReferencePolygon]:
        """Fetch and normalize polygons for this agency layer."""

    def request_with_retry(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Execute an HTTP request via `httpx` with exponential backoff on transient failures.

        Retries on `httpx.TimeoutException`, `httpx.TransportError`, and HTTP status codes
        in `{429, 500, 502, 503, 504}`. Fails fast with `GeoLayerRequestError` on 4xx.
        """
        max_attempts = max(1, 1 + self.config.max_retries)
        merged_headers = {**self.config.default_headers, **(headers or {})}

        for attempt in range(1, max_attempts + 1):
            try:
                response = self._client.request(
                    method=method,
                    url=url,
                    params=params,
                    headers=merged_headers or None,
                )
            except httpx.TimeoutException as exc:
                if attempt >= max_attempts:
                    raise GeoLayerUnavailableError(
                        f"Tempo esgotado ao consultar a base pública ({self.layer_type}).",
                        code="timeout",
                        layer=self.layer_type,
                    ) from exc
                self._sleep(self._compute_backoff_delay(attempt))
                continue
            except httpx.TransportError as exc:
                if attempt >= max_attempts:
                    raise GeoLayerUnavailableError(
                        f"Falha de conexão ao consultar a base pública ({self.layer_type}).",
                        code="transport_error",
                        layer=self.layer_type,
                    ) from exc
                self._sleep(self._compute_backoff_delay(attempt))
                continue

            if response.status_code < 400:
                return response

            if response.status_code in TRANSIENT_HTTP_STATUS_CODES:
                if attempt >= max_attempts:
                    raise GeoLayerUnavailableError(
                        f"Serviço externo ({self.layer_type}) indisponível (HTTP {response.status_code}).",
                        code=f"http_{response.status_code}",
                        layer=self.layer_type,
                        status_code=response.status_code,
                    )
                delay = self._resolve_retry_delay(response, attempt)
                self._sleep(delay)
                continue

            error_code = (
                "access_blocked_403"
                if response.status_code == 403
                else f"http_{response.status_code}"
            )
            raise GeoLayerRequestError(
                f"A base pública ({self.layer_type}) rejeitou a requisição (HTTP {response.status_code}).",
                code=error_code,
                layer=self.layer_type,
                status_code=response.status_code,
            )

        raise GeoLayerUnavailableError(
            f"Não foi possível concluir a consulta à base ({self.layer_type}).",
            layer=self.layer_type,
        )

    def _build_http_client(
        self,
        config: GeoClientConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> httpx.Client:
        """Instantiate an `httpx.Client` from `GeoClientConfig`."""
        return httpx.Client(
            timeout=httpx.Timeout(config.timeout_seconds),
            follow_redirects=True,
            verify=self._build_ssl_verify(config),
            transport=transport,
        )

    @staticmethod
    def _build_ssl_verify(config: GeoClientConfig) -> bool | ssl.SSLContext:
        """Build the TLS verification argument, lowering OpenSSL security level when needed."""
        if not config.allow_legacy_tls:
            return config.verify_ssl

        # Some older Brazilian public GeoServers reject OpenSSL 3's default @SECLEVEL=2 handshake.
        context = ssl.create_default_context()
        context.set_ciphers("DEFAULT:@SECLEVEL=1")
        if not config.verify_ssl:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context

    def _resolve_retry_delay(self, response: httpx.Response, attempt: int) -> float:
        """Respect numeric `Retry-After` header when present, otherwise use jittered backoff."""
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            try:
                parsed = float(retry_after.strip())
                if parsed >= 0:
                    return min(parsed, self.config.backoff_max_seconds)
            except ValueError:
                pass
        return self._compute_backoff_delay(attempt)

    def _compute_backoff_delay(self, attempt: int) -> float:
        """Compute bounded exponential backoff with small uniform jitter."""
        raw = self.config.backoff_base_seconds * (2 ** (attempt - 1))
        capped = min(raw, self.config.backoff_max_seconds)
        jitter = random.uniform(0.0, capped * 0.2)
        return capped + jitter
