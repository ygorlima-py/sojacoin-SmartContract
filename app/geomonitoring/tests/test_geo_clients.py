"""Tests for public geo layer API clients (`Protocol`, `ABC`, `httpx` retry, WFS, and 5 agencies)."""

from datetime import date
import json
import ssl

from django.contrib.gis.geos import MultiPolygon
from django.test import SimpleTestCase, override_settings
import httpx

from geomonitoring.clients import (
    BaseGeoLayerClient,
    FunaiIndigenousLandClient,
    GeoLayerProvider,
    IbamaEmbargoClient,
    IcmbioConservationUnitClient,
    ProdesDeforestationClient,
    SicarCarClient,
    get_geo_layer_client,
)
from geomonitoring.exceptions import (
    GeoLayerPayloadError,
    GeoLayerRequestError,
    GeoLayerUnavailableError,
)
from geomonitoring.models import ReferenceGeoLayerPolygon
from geomonitoring.types import GeoClientConfig, GeoLayerQuery

RING_A = [
    [-55.50, -11.80],
    [-55.49, -11.80],
    [-55.49, -11.81],
    [-55.50, -11.81],
    [-55.50, -11.80],
]


def _feature(geom: dict | None, props: dict, feature_id: str = "feat.1") -> dict:
    return {
        "type": "Feature",
        "id": feature_id,
        "geometry": geom,
        "properties": props,
    }


def _fc(features: list[dict]) -> dict:
    return {"type": "FeatureCollection", "features": features}


class GeoClientsInfrastructureTests(SimpleTestCase):
    """Covers `Protocol` conformance, `httpx` retries/backoff, fast-fail 4xx, and WFS edge cases."""

    def test_registry_instantiates_all_five_clients_conforming_to_protocol(self) -> None:
        for layer_type in ReferenceGeoLayerPolygon.LayerType.values:
            client = get_geo_layer_client(layer_type)
            self.assertIsInstance(client, GeoLayerProvider)
            self.assertEqual(client.layer_type, layer_type)
            client.close()

        with self.assertRaises(GeoLayerRequestError) as ctx:
            get_geo_layer_client("unknown_layer")
        self.assertEqual(ctx.exception.code, "unknown_layer_type")

    def test_retries_transient_timeout_503_and_429_respecting_retry_after(self) -> None:
        attempts = 0
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise httpx.ReadTimeout("timed out", request=request)
            if attempts == 2:
                return httpx.Response(503, text="Service Unavailable")
            if attempts == 3:
                return httpx.Response(429, headers={"Retry-After": "1.5"}, text="Rate limited")
            return httpx.Response(
                200,
                json=_fc(
                    [
                        _feature(
                            {"type": "Polygon", "coordinates": [RING_A]},
                            {"terrai_codigo": "101", "terrai_nome": "TI Exemplo", "uf_sigla": "MT"},
                        )
                    ]
                ),
            )

        config = GeoClientConfig(
            base_url="https://example.test/ows",
            max_retries=3,
            backoff_base_seconds=0.1,
            backoff_max_seconds=5.0,
        )
        with FunaiIndigenousLandClient(
            config=config,
            transport=httpx.MockTransport(handler),
            sleep_fn=sleeps.append,
        ) as client:
            polygons = client.fetch_polygons(GeoLayerQuery(state_uf="mt"))

        self.assertEqual(attempts, 4)
        self.assertEqual(len(sleeps), 3)
        self.assertEqual(sleeps[2], 1.5)
        self.assertEqual(len(polygons), 1)
        self.assertEqual(polygons[0].external_id, "101")

    def test_exhausted_retries_raises_unavailable_error_and_403_fails_fast(self) -> None:
        attempts_502 = 0

        def handler_502(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts_502
            attempts_502 += 1
            return httpx.Response(502, text="Bad Gateway")

        config = GeoClientConfig(base_url="https://example.test/ows", max_retries=2)
        with IbamaEmbargoClient(
            config=config,
            transport=httpx.MockTransport(handler_502),
            sleep_fn=lambda _d: None,
        ) as client:
            with self.assertRaises(GeoLayerUnavailableError) as ctx_502:
                client.fetch_polygons()
        self.assertEqual(attempts_502, 3)
        self.assertEqual(ctx_502.exception.status_code, 502)

        attempts_403 = 0

        def handler_403(_request: httpx.Request) -> httpx.Response:
            nonlocal attempts_403
            attempts_403 += 1
            return httpx.Response(403, text="Acesso Bloqueado")

        with IbamaEmbargoClient(
            config=config,
            transport=httpx.MockTransport(handler_403),
            sleep_fn=lambda _d: None,
        ) as client:
            with self.assertRaises(GeoLayerRequestError) as ctx_403:
                client.fetch_polygons()
        self.assertEqual(attempts_403, 1)
        self.assertEqual(ctx_403.exception.code, "access_blocked_403")
        self.assertEqual(ctx_403.exception.status_code, 403)

    def test_payload_errors_on_service_exception_xml_and_invalid_schema(self) -> None:
        xml_err = httpx.MockTransport(
            lambda _r: httpx.Response(200, text="<ServiceExceptionReport>bad layer</ServiceExceptionReport>")
        )
        config = GeoClientConfig(base_url="https://example.test/ows", max_retries=0)
        with IcmbioConservationUnitClient(config=config, transport=xml_err) as client:
            with self.assertRaises(GeoLayerPayloadError) as ctx_xml:
                client.fetch_polygons()
        self.assertEqual(ctx_xml.exception.code, "wfs_service_exception")

        bad_schema = httpx.MockTransport(lambda _r: httpx.Response(200, json={"type": "NotCollection"}))
        with IcmbioConservationUnitClient(config=config, transport=bad_schema) as client:
            with self.assertRaises(GeoLayerPayloadError) as ctx_schema:
                client.fetch_polygons()
        self.assertEqual(ctx_schema.exception.code, "invalid_wfs_schema")

    def test_wfs_pagination_and_cql_bbox_combination(self) -> None:
        seen_params: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            params = dict(request.url.params)
            seen_params.append(params)
            start_idx = int(params.get("startIndex", "0"))
            if start_idx == 0:
                return httpx.Response(
                    200,
                    json=_fc(
                        [
                            _feature(
                                {"type": "Polygon", "coordinates": [RING_A]},
                                {"cnuc": "UC-1", "nomeuc": "Parque A", "uf": "MT"},
                            )
                        ]
                    ),
                )
            return httpx.Response(200, json=_fc([]))

        config = GeoClientConfig(base_url="https://example.test/ows", page_size=1, max_retries=0)
        with IcmbioConservationUnitClient(config=config, transport=httpx.MockTransport(handler)) as client:
            items = client.fetch_polygons(
                GeoLayerQuery(state_uf="mt", bbox=(-56.0, -13.0, -54.0, -11.0))
            )

        self.assertEqual(len(items), 1)
        self.assertEqual(len(seen_params), 2)
        self.assertEqual(seen_params[0]["startIndex"], "0")
        self.assertEqual(seen_params[1]["startIndex"], "1")
        # Both state_uf and bbox must merge into CQL_FILTER instead of dual BBOX+CQL_FILTER
        self.assertNotIn("bbox", seen_params[0])
        self.assertIn("uf='MT'", seen_params[0]["CQL_FILTER"])
        self.assertIn("BBOX(geom,-56.0,-13.0,-54.0,-11.0,'EPSG:4326')", seen_params[0]["CQL_FILTER"])

    def test_invalid_query_parameters_fail_before_network(self) -> None:
        called = False

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            return httpx.Response(200, json=_fc([]))

        config = GeoClientConfig(base_url="https://example.test/ows")
        with FunaiIndigenousLandClient(config=config, transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(GeoLayerRequestError) as ctx_uf:
                client.fetch_polygons(GeoLayerQuery(state_uf="MTT"))
            self.assertEqual(ctx_uf.exception.code, "invalid_state_uf")

            with self.assertRaises(GeoLayerRequestError) as ctx_bbox:
                client.fetch_polygons(GeoLayerQuery(bbox=(-54.0, -11.0, -56.0, -13.0)))
            self.assertEqual(ctx_bbox.exception.code, "invalid_bbox")

        self.assertFalse(called)

    def test_connect_error_and_remote_protocol_error_map_to_transport_error_and_agency_defaults(self) -> None:
        connect_attempts = 0

        def connect_handler(request: httpx.Request) -> httpx.Response:
            nonlocal connect_attempts
            connect_attempts += 1
            raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]", request=request)

        cfg = GeoClientConfig(base_url="https://example.test/ows", max_retries=1)
        with FunaiIndigenousLandClient(
            config=cfg,
            transport=httpx.MockTransport(connect_handler),
            sleep_fn=lambda _d: None,
        ) as funai_client:
            with self.assertRaises(GeoLayerUnavailableError) as ctx_ssl:
                funai_client.fetch_polygons(GeoLayerQuery(state_uf="RO"))
        self.assertEqual(connect_attempts, 2)
        self.assertEqual(ctx_ssl.exception.code, "transport_error")

        proto_attempts = 0

        def proto_handler(request: httpx.Request) -> httpx.Response:
            nonlocal proto_attempts
            proto_attempts += 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)

        with SicarCarClient(
            config=cfg,
            transport=httpx.MockTransport(proto_handler),
            sleep_fn=lambda _d: None,
        ) as sicar_client:
            with self.assertRaises(GeoLayerUnavailableError) as ctx_proto:
                sicar_client.fetch_polygons(GeoLayerQuery(state_uf="RO"))
        self.assertEqual(proto_attempts, 2)
        self.assertEqual(ctx_proto.exception.code, "transport_error")

        # Default settings prevent regressions on FUNAI SSL chain, SICAR legacy TLS & PRODES 60s timeout
        with FunaiIndigenousLandClient() as default_funai:
            self.assertFalse(default_funai.config.verify_ssl)
            self.assertTrue(default_funai.config.allow_legacy_tls)
        with override_settings(GEOMONITORING_FUNAI_SSL_VERIFY=True):
            with FunaiIndigenousLandClient() as strict_funai:
                self.assertTrue(strict_funai.config.verify_ssl)

        with SicarCarClient() as default_sicar:
            self.assertTrue(default_sicar.config.verify_ssl)
            self.assertTrue(default_sicar.config.allow_legacy_tls)
        with override_settings(
            GEOMONITORING_SICAR_SSL_VERIFY=False,
            GEOMONITORING_SICAR_ALLOW_LEGACY_TLS=False,
        ):
            with SicarCarClient() as custom_sicar:
                self.assertFalse(custom_sicar.config.verify_ssl)
                self.assertFalse(custom_sicar.config.allow_legacy_tls)

        with ProdesDeforestationClient() as default_prodes:
            self.assertEqual(default_prodes.config.timeout_seconds, 60.0)
        with override_settings(GEOMONITORING_PRODES_TIMEOUT_SECONDS=90.0):
            with ProdesDeforestationClient() as custom_prodes:
                self.assertEqual(custom_prodes.config.timeout_seconds, 90.0)

    def test_build_ssl_verify_respects_allow_legacy_tls_and_verify_ssl(self) -> None:
        self.assertTrue(
            BaseGeoLayerClient._build_ssl_verify(
                GeoClientConfig(base_url="https://example.test", verify_ssl=True, allow_legacy_tls=False)
            )
        )
        self.assertFalse(
            BaseGeoLayerClient._build_ssl_verify(
                GeoClientConfig(base_url="https://example.test", verify_ssl=False, allow_legacy_tls=False)
            )
        )

        strict_legacy_ctx = BaseGeoLayerClient._build_ssl_verify(
            GeoClientConfig(base_url="https://example.test", verify_ssl=True, allow_legacy_tls=True)
        )
        self.assertIsInstance(strict_legacy_ctx, ssl.SSLContext)
        assert isinstance(strict_legacy_ctx, ssl.SSLContext)
        self.assertEqual(strict_legacy_ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(strict_legacy_ctx.check_hostname)

        relaxed_legacy_ctx = BaseGeoLayerClient._build_ssl_verify(
            GeoClientConfig(base_url="https://example.test", verify_ssl=False, allow_legacy_tls=True)
        )
        self.assertIsInstance(relaxed_legacy_ctx, ssl.SSLContext)
        assert isinstance(relaxed_legacy_ctx, ssl.SSLContext)
        self.assertEqual(relaxed_legacy_ctx.verify_mode, ssl.CERT_NONE)
        self.assertFalse(relaxed_legacy_ctx.check_hostname)


class ConcreteAgencyClientsTests(SimpleTestCase):
    """Covers field normalization and quirks for each of the 5 Brazilian public agencies."""

    def test_ibama_prodes_funai_icmbio_and_sicar_parsing(self) -> None:
        config = GeoClientConfig(base_url="https://example.test/ows", max_retries=0)

        # 1. IBAMA (including point-only feature skipped cleanly)
        ibama_transport = httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json=_fc(
                    [
                        _feature({"type": "Point", "coordinates": [-55.5, -11.8]}, {"num_tad": "IGNORE"}),
                        _feature(
                            {"type": "Polygon", "coordinates": [RING_A]},
                            {
                                "num_tad": "TAD-9081",
                                "nom_pessoa": "Fazenda Irregular",
                                "sig_uf": "mt",
                                "dat_embargo": "15/08/2024",
                            },
                        ),
                    ]
                ),
            )
        )
        with IbamaEmbargoClient(config=config, transport=ibama_transport) as ibama:
            ibama_rows = ibama.fetch_polygons()
        self.assertEqual(len(ibama_rows), 1)
        self.assertEqual(ibama_rows[0].external_id, "TAD-9081")
        self.assertEqual(ibama_rows[0].state_uf, "MT")
        self.assertEqual(ibama_rows[0].reference_date, date(2024, 8, 15))
        self.assertIsInstance(ibama_rows[0].geom, MultiPolygon)

        # 2. PRODES (queries configured layers and prefixes ID by biome)
        prodes_requests: list[str] = []

        def prodes_handler(request: httpx.Request) -> httpx.Response:
            type_names = request.url.params.get("typeNames", "")
            prodes_requests.append(type_names)
            return httpx.Response(
                200,
                json=_fc(
                    [
                        _feature(
                            {"type": "Polygon", "coordinates": [RING_A]},
                            {"uuid": "abc-1", "class_name": "d2024", "state": "MT", "year": 2024},
                        )
                    ]
                ),
            )

        with ProdesDeforestationClient(config=config, transport=httpx.MockTransport(prodes_handler)) as prodes:
            prodes_rows = prodes.fetch_polygons(GeoLayerQuery(state_uf="MT"))
        self.assertEqual(len(prodes_requests), 2)
        self.assertEqual(len(prodes_rows), 2)
        self.assertEqual(prodes_rows[0].external_id, "prodes-cerrado-nb:abc-1")
        self.assertEqual(prodes_rows[0].reference_date, date(2024, 1, 1))

        # 3. SICAR / CAR enforces state_uf and builds state-specific layer name
        sicar_params: list[dict[str, str]] = []

        def sicar_handler(request: httpx.Request) -> httpx.Response:
            sicar_params.append(dict(request.url.params))
            return httpx.Response(
                200,
                json=_fc(
                    [
                        _feature(
                            {"type": "Polygon", "coordinates": [RING_A]},
                            {"cod_imovel": "MT-5107909-XYZ", "condicao": "AT", "uf": "MT"},
                        )
                    ]
                ),
            )

        with SicarCarClient(config=config, transport=httpx.MockTransport(sicar_handler)) as sicar:
            with self.assertRaises(GeoLayerRequestError) as ctx_no_uf:
                sicar.fetch_polygons(GeoLayerQuery())
            self.assertEqual(ctx_no_uf.exception.code, "state_uf_required")

            car_rows = sicar.fetch_polygons(GeoLayerQuery(state_uf="mt"))
        self.assertEqual(sicar_params[0]["typeNames"], "sicar:sicar_imoveis_mt")
        self.assertEqual(car_rows[0].external_id, "MT-5107909-XYZ")
        self.assertIn("CAR MT-5107909-XYZ", car_rows[0].name)

        # 4. FUNAI & 5. ICMBio real field shapes
        funai_transport = httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json=_fc(
                    [
                        _feature(
                            {"type": "MultiPolygon", "coordinates": [[RING_A]]},
                            {
                                "terrai_codigo": 39101,
                                "terrai_nome": "Parque do Xingu",
                                "uf_sigla": "MT",
                                "data_atualizacao": "2023-11-20",
                            },
                        )
                    ]
                ),
            )
        )
        with FunaiIndigenousLandClient(config=config, transport=funai_transport) as funai:
            funai_rows = funai.fetch_polygons()
        self.assertEqual(funai_rows[0].external_id, "39101")
        self.assertEqual(funai_rows[0].name, "Parque do Xingu")
        self.assertEqual(funai_rows[0].reference_date, date(2023, 11, 20))

        icmbio_transport = httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json=_fc(
                    [
                        _feature(
                            {"type": "Polygon", "coordinates": [RING_A]},
                            {"cnuc": "0000.00.0199", "nomeuc": "PARNA Juruena", "uf": "MT", "criacaoano": "2006"},
                        )
                    ]
                ),
            )
        )
        with IcmbioConservationUnitClient(config=config, transport=icmbio_transport) as icmbio:
            icmbio_rows = icmbio.fetch_polygons()
        self.assertEqual(icmbio_rows[0].external_id, "0000.00.0199")
        self.assertEqual(icmbio_rows[0].name, "PARNA Juruena")
        self.assertEqual(icmbio_rows[0].reference_date, date(2006, 1, 1))
