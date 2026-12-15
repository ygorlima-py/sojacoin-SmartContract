"""Edge-case and regression tests for `layer_sync.py` and `sync_geo_layers` command."""

from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from geomonitoring.exceptions import (
    GeoImportError,
    GeoLayerRequestError,
    GeoLayerUnavailableError,
)
from geomonitoring.models import FarmProperty, ReferenceGeoLayerPolygon
from geomonitoring.services.layer_sync import (
    import_reference_layer_from_file,
    resolve_sync_target_ufs,
    sync_all_reference_layers,
    sync_geo_layer,
    upsert_reference_polygons,
)
from geomonitoring.types import (
    GeoLayerBatchSyncResult,
    GeoLayerQuery,
    GeoLayerSyncFailure,
    GeoLayerSyncResult,
    NormalizedReferencePolygon,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon

User = get_user_model()


def _poly(lon_offset: float = 0.0, *, has_z: bool = False) -> Polygon:
    if has_z:
        return Polygon(
            (
                (-55.50 + lon_offset, -11.80, 350.0),
                (-55.49 + lon_offset, -11.80, 350.0),
                (-55.49 + lon_offset, -11.81, 350.0),
                (-55.50 + lon_offset, -11.81, 350.0),
                (-55.50 + lon_offset, -11.80, 350.0),
            ),
            srid=4326,
        )
    return Polygon(
        (
            (-55.50 + lon_offset, -11.80),
            (-55.49 + lon_offset, -11.80),
            (-55.49 + lon_offset, -11.81),
            (-55.50 + lon_offset, -11.81),
            (-55.50 + lon_offset, -11.80),
        ),
        srid=4326,
    )


class _FakeProvider:
    """In-memory `GeoLayerProvider` stub tracking calls and cleanup."""

    def __init__(
        self,
        layer_type: str,
        *,
        records: list[NormalizedReferencePolygon] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.layer_type = layer_type
        self._records = records or []
        self._error = error
        self.queries: list[GeoLayerQuery | None] = []
        self.closed = False

    def fetch_polygons(self, query: GeoLayerQuery | None = None) -> list[NormalizedReferencePolygon]:
        self.queries.append(query)
        if self._error is not None:
            raise self._error
        return list(self._records)

    def close(self) -> None:
        self.closed = True


class LayerSyncEdgeCasesTests(TestCase):
    """Covers idempotency, bulk updates, duplicates, deactivation safety, cron resilience, and CLI."""

    def test_idempotent_upsert_deduplicates_updates_timestamp_and_normalizes_3d_geom(self) -> None:
        rec_initial = NormalizedReferencePolygon(
            layer=ReferenceGeoLayerPolygon.LayerType.FUNAI if hasattr(ReferenceGeoLayerPolygon.LayerType, "FUNAI") else ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
            external_id="TI-001",
            name="Terra Inicial",
            state_uf="mt",
            reference_date=date(2023, 1, 10),
            geom=_poly(has_z=True),
            attributes_json={"fase_ti": "Regularizada"},
        )
        # Duplicate external_id in the same payload must collapse cleanly without IntegrityError
        rec_dup_updated = NormalizedReferencePolygon(
            layer=ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
            external_id="TI-001",
            name="Terra Consolidada",
            state_uf="MT",
            reference_date=date(2024, 5, 20),
            geom=_poly(0.02),
            attributes_json={"fase_ti": "Homologada"},
        )

        first = upsert_reference_polygons(
            ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
            [rec_initial, rec_dup_updated],
        )
        self.assertEqual(first.fetched_count, 2)
        self.assertEqual(first.created_count, 1)
        self.assertEqual(first.updated_count, 0)

        stored = ReferenceGeoLayerPolygon.objects.get(
            layer=ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
            external_id="TI-001",
        )
        self.assertEqual(stored.name, "Terra Consolidada")
        self.assertEqual(stored.state_uf, "MT")
        self.assertFalse(stored.geom.hasz)

        # Backdate updated_at artificially to verify bulk_update stamps a newer updated_at
        old_time = timezone.now() - timedelta(days=5)
        ReferenceGeoLayerPolygon.objects.filter(pk=stored.pk).update(updated_at=old_time, is_active=False)

        second = upsert_reference_polygons(
            ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
            [rec_dup_updated],
        )
        self.assertEqual(second.created_count, 0)
        self.assertEqual(second.updated_count, 1)

        stored.refresh_from_db()
        self.assertTrue(stored.is_active)
        self.assertGreater(stored.updated_at, old_time)

    def test_upsert_validation_and_chunking_across_batches(self) -> None:
        layer = ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT
        with self.assertRaises(GeoLayerRequestError) as ctx_unknown:
            upsert_reference_polygons("nao_existe", [])
        self.assertEqual(ctx_unknown.exception.code, "unknown_layer_type")

        with self.assertRaises(GeoLayerRequestError) as ctx_mismatch:
            upsert_reference_polygons(
                layer,
                [
                    NormalizedReferencePolygon(
                        layer=ReferenceGeoLayerPolygon.LayerType.PRODES,
                        external_id="X1",
                        name="Wrong layer",
                        state_uf="MT",
                        reference_date=None,
                        geom=normalize_to_multipolygon(_poly()),
                    )
                ],
            )
        self.assertEqual(ctx_mismatch.exception.code, "layer_mismatch")

        with self.assertRaises(GeoLayerRequestError) as ctx_id:
            upsert_reference_polygons(
                layer,
                [
                    NormalizedReferencePolygon(
                        layer=layer,
                        external_id="   ",
                        name="No ID",
                        state_uf="MT",
                        reference_date=None,
                        geom=normalize_to_multipolygon(_poly()),
                    )
                ],
            )
        self.assertEqual(ctx_id.exception.code, "missing_external_id")

        # Exercise chunking boundary with BATCH_WRITE_SIZE=2 across 5 records
        records = [
            NormalizedReferencePolygon(
                layer=layer,
                external_id=f"UC-{idx}",
                name=f"Parque {idx}",
                state_uf="MT",
                reference_date=None,
                geom=normalize_to_multipolygon(_poly(idx * 0.01)),
            )
            for idx in range(5)
        ]
        with patch("geomonitoring.services.layer_sync.BATCH_WRITE_SIZE", 2):
            res_create = upsert_reference_polygons(layer, records)
            res_update = upsert_reference_polygons(layer, records)
        self.assertEqual(res_create.created_count, 5)
        self.assertEqual(res_update.updated_count, 5)
        self.assertEqual(ReferenceGeoLayerPolygon.objects.filter(layer=layer).count(), 5)

    def test_deactivation_guards_against_partial_empty_and_cross_state_wipes(self) -> None:
        layer = ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO
        provider_empty = _FakeProvider(layer, records=[])

        # Partial bbox or limit sync must refuse deactivate_missing=True before calling provider
        with self.assertRaises(GeoLayerRequestError) as ctx_limit:
            sync_geo_layer(provider_empty, query=GeoLayerQuery(limit=10), deactivate_missing=True)
        self.assertEqual(ctx_limit.exception.code, "partial_sync_cannot_deactivate")

        with self.assertRaises(GeoLayerRequestError) as ctx_bbox:
            sync_geo_layer(
                provider_empty,
                query=GeoLayerQuery(bbox=(-56.0, -12.0, -55.0, -11.0)),
                deactivate_missing=True,
            )
        self.assertEqual(ctx_bbox.exception.code, "partial_sync_cannot_deactivate")
        self.assertEqual(len(provider_empty.queries), 0)

        # Seed MT and GO active polygons
        mt_keep = ReferenceGeoLayerPolygon.objects.create(
            layer=layer,
            external_id="TAD-MT-KEEP",
            name="Keep MT",
            state_uf="MT",
            geom=normalize_to_multipolygon(_poly()),
        )
        mt_drop = ReferenceGeoLayerPolygon.objects.create(
            layer=layer,
            external_id="TAD-MT-DROP",
            name="Desembargado MT",
            state_uf="MT",
            geom=normalize_to_multipolygon(_poly(0.05)),
        )
        go_other_state = ReferenceGeoLayerPolygon.objects.create(
            layer=layer,
            external_id="TAD-GO-1",
            name="Keep GO",
            state_uf="GO",
            geom=normalize_to_multipolygon(_poly(0.10)),
        )

        # Empty response must NOT accidentally deactivate existing polygons
        empty_sync = sync_geo_layer(
            provider_empty,
            query=GeoLayerQuery(state_uf="MT"),
            deactivate_missing=True,
        )
        self.assertEqual(empty_sync.deactivated_count, 0)
        mt_drop.refresh_from_db()
        self.assertTrue(mt_drop.is_active)

        # Returning only TAD-MT-KEEP with state_uf="MT" deactivates TAD-MT-DROP without touching GO
        provider_mt = _FakeProvider(
            layer,
            records=[
                NormalizedReferencePolygon(
                    layer=layer,
                    external_id="TAD-MT-KEEP",
                    name="Keep MT",
                    state_uf="MT",
                    reference_date=None,
                    geom=normalize_to_multipolygon(_poly()),
                )
            ],
        )
        mt_sync = sync_geo_layer(
            provider_mt,
            query=GeoLayerQuery(state_uf="MT"),
            deactivate_missing=True,
        )
        self.assertEqual(mt_sync.deactivated_count, 1)
        mt_keep.refresh_from_db()
        mt_drop.refresh_from_db()
        go_other_state.refresh_from_db()
        self.assertTrue(mt_keep.is_active)
        self.assertFalse(mt_drop.is_active)
        self.assertTrue(go_other_state.is_active)

    def test_cron_batch_sync_isolates_failures_closes_providers_and_resolves_car_ufs(self) -> None:
        user = User.objects.create_user(username="sync_farmer", password="secret")
        FarmProperty.objects.create(created_by=user, name="Fazenda MT", state_uf="mt")
        FarmProperty.objects.create(created_by=user, name="Fazenda GO", state_uf="GO")

        with override_settings(GEOMONITORING_DEFAULT_SYNC_UFS=("BA", "MT")):
            self.assertEqual(resolve_sync_target_ufs(None), ("GO", "MT", "BA"))

        providers: dict[str, _FakeProvider] = {
            ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND: _FakeProvider(
                ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
                records=[
                    NormalizedReferencePolygon(
                        layer=ReferenceGeoLayerPolygon.LayerType.INDIGENOUS_LAND,
                        external_id="TI-OK",
                        name="TI Saudavel",
                        state_uf="MT",
                        reference_date=None,
                        geom=normalize_to_multipolygon(_poly()),
                    )
                ],
            ),
            ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO: _FakeProvider(
                ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
                error=GeoLayerRequestError(
                    "Bloqueado",
                    code="access_blocked_403",
                    layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
                    status_code=403,
                ),
            ),
            ReferenceGeoLayerPolygon.LayerType.PRODES: _FakeProvider(
                ReferenceGeoLayerPolygon.LayerType.PRODES,
                error=GeoLayerUnavailableError(
                    "Timeout",
                    code="timeout",
                    layer=ReferenceGeoLayerPolygon.LayerType.PRODES,
                ),
            ),
            ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT: _FakeProvider(
                ReferenceGeoLayerPolygon.LayerType.CONSERVATION_UNIT,
                records=[],
            ),
            ReferenceGeoLayerPolygon.LayerType.CAR: _FakeProvider(
                ReferenceGeoLayerPolygon.LayerType.CAR,
                records=[
                    NormalizedReferencePolygon(
                        layer=ReferenceGeoLayerPolygon.LayerType.CAR,
                        external_id="CAR-1",
                        name="CAR 1",
                        state_uf="",
                        reference_date=None,
                        geom=normalize_to_multipolygon(_poly(0.03)),
                    )
                ],
            ),
        }

        batch = sync_all_reference_layers(
            client_factory=lambda layer: providers[layer],
        )

        # Healthy layers succeeded even though IBAMA and PRODES failed
        self.assertTrue(batch.has_failures)
        self.assertEqual(len(batch.failures), 2)
        self.assertEqual({f.layer for f in batch.failures}, {"ibama_embargo", "prodes"})
        self.assertEqual(batch.total_created, 2)
        # CAR ran once per farm UF (GO and MT) and closed every provider
        self.assertEqual([q.state_uf for q in providers["car"].queries if q], ["GO", "MT"])
        self.assertTrue(all(p.closed for p in providers.values()))

    def test_cron_batch_skips_car_cleanly_when_no_farm_ufs_exist(self) -> None:
        providers: dict[str, _FakeProvider] = {
            layer: _FakeProvider(layer, records=[])
            for layer in ReferenceGeoLayerPolygon.LayerType.values
        }
        with override_settings(GEOMONITORING_DEFAULT_SYNC_UFS=()):
            batch = sync_all_reference_layers(client_factory=lambda layer: providers[layer])
        self.assertIn(ReferenceGeoLayerPolygon.LayerType.CAR, batch.skipped_layers)
        self.assertFalse(batch.has_failures)

    def test_import_reference_layer_from_local_file_handles_uppercase_attrs_and_missing_path(self) -> None:
        with self.assertRaises(GeoImportError) as ctx_missing:
            import_reference_layer_from_file(
                ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
                "/tmp/does_not_exist_geomonitoring.geojson",
            )
        self.assertEqual(ctx_missing.exception.code, "file_not_found")

        payload = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {
                        "NUM_TAD": "TAD-UPPER-77",
                        "NOM_PESSOA": "Autuado Teste",
                        "SIG_UF": "pa",
                        "DAT_EMBARGO": "05/03/2024",
                    },
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [-55.50, -11.80],
                                [-55.49, -11.80],
                                [-55.49, -11.81],
                                [-55.50, -11.81],
                                [-55.50, -11.80],
                            ]
                        ],
                    },
                },
                {
                    "type": "Feature",
                    "properties": {},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [-55.48, -11.80],
                                [-55.47, -11.80],
                                [-55.47, -11.81],
                                [-55.48, -11.81],
                                [-55.48, -11.80],
                            ]
                        ],
                    },
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            geojson_path = Path(tmp_dir) / "embargos_oficial.geojson"
            geojson_path.write_text(json.dumps(payload), encoding="utf-8")

            res = import_reference_layer_from_file(
                ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
                geojson_path,
                state_uf="mt",
            )

        self.assertEqual(res.created_count, 2)
        first = ReferenceGeoLayerPolygon.objects.get(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="TAD-UPPER-77",
        )
        second = ReferenceGeoLayerPolygon.objects.get(
            layer=ReferenceGeoLayerPolygon.LayerType.IBAMA_EMBARGO,
            external_id="file:embargos_oficial:2",
        )
        self.assertEqual(first.state_uf, "PA")
        self.assertEqual(first.reference_date, date(2024, 3, 5))
        self.assertEqual(second.state_uf, "MT")


class SyncGeoLayersManagementCommandTests(TestCase):
    """Covers `manage.py sync_geo_layers` CLI validation, file import, and batch output."""

    def test_cli_validation_errors(self) -> None:
        with self.assertRaises(CommandError):
            call_command("sync_geo_layers")

        with self.assertRaises(CommandError):
            call_command("sync_geo_layers", "--all", "--layer", "prodes")

        with self.assertRaises(CommandError):
            call_command("sync_geo_layers", "--all", "--file", "/tmp/a.geojson")

        with self.assertRaises(CommandError):
            call_command(
                "sync_geo_layers",
                "--layer",
                "ibama_embargo",
                "--file",
                "/tmp/a.geojson",
                "--limit",
                "5",
            )

    def test_cli_local_file_import_and_batch_execution(self) -> None:
        payload = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"num_tad": "CLI-TAD-1", "nom_pessoa": "CLI Embargo", "sig_uf": "MT"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [-55.50, -11.80],
                                [-55.49, -11.80],
                                [-55.49, -11.81],
                                [-55.50, -11.81],
                                [-55.50, -11.80],
                            ]
                        ],
                    },
                }
            ],
        }
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp_dir:
            geojson_path = Path(tmp_dir) / "cli_embargo.geojson"
            geojson_path.write_text(json.dumps(payload), encoding="utf-8")
            call_command(
                "sync_geo_layers",
                "--layer",
                "ibama_embargo",
                "--file",
                str(geojson_path),
                stdout=stdout,
            )

        self.assertIn("criados=1", stdout.getvalue())
        self.assertTrue(
            ReferenceGeoLayerPolygon.objects.filter(
                layer="ibama_embargo",
                external_id="CLI-TAD-1",
            ).exists()
        )

        mock_batch = GeoLayerBatchSyncResult(
            results=(
                GeoLayerSyncResult(
                    layer="indigenous_land",
                    fetched_count=3,
                    created_count=2,
                    updated_count=1,
                ),
            ),
            failures=(
                GeoLayerSyncFailure(
                    layer="ibama_embargo",
                    error_code="access_blocked_403",
                    message="Bloqueado",
                ),
            ),
            skipped_layers=("car",),
        )
        out_batch = io.StringIO()
        err_batch = io.StringIO()
        with patch(
            "geomonitoring.management.commands.sync_geo_layers.sync_all_reference_layers",
            return_value=mock_batch,
        ):
            call_command(
                "sync_geo_layers",
                "--all",
                "--uf",
                "MT",
                stdout=out_batch,
                stderr=err_batch,
            )
        self.assertIn("[OK] indigenous_land", out_batch.getvalue())
        self.assertIn("[SKIP] car", out_batch.getvalue())
        self.assertIn("[FAIL] ibama_embargo [access_blocked_403]", err_batch.getvalue())

    def test_wfs_streaming_past_max_pages_start_index_and_cli_live_progress(self) -> None:
        from django.core.management.base import CommandError
        import httpx

        from geomonitoring.clients import SicarCarClient
        from geomonitoring.types import GeoClientConfig, GeoLayerBatchProgress

        # Seed one stale CAR polygon for RO to verify multi-batch deactivation at stream end
        ReferenceGeoLayerPolygon.objects.create(
            layer="car",
            external_id="RO-STALE-OLD",
            name="CAR Antigo",
            state_uf="RO",
            geom=normalize_to_multipolygon(_poly(0.12)),
        )

        features = [
            {
                "type": "Feature",
                "id": f"car.{idx}",
                "geometry": {"type": "Polygon", "coordinates": [[
                    [-63.0 + idx * 0.01, -9.0],
                    [-62.995 + idx * 0.01, -9.0],
                    [-62.995 + idx * 0.01, -9.005],
                    [-63.0 + idx * 0.01, -9.005],
                    [-63.0 + idx * 0.01, -9.0],
                ]]},
                "properties": {"cod_imovel": f"RO-ITEM-{idx}", "nom_imovel": f"Imovel {idx}", "uf": "RO"},
            }
            for idx in range(5)
        ]

        seen_start_indices: list[int] = []

        def wfs_handler(request: httpx.Request) -> httpx.Response:
            start = int(request.url.params.get("startIndex", "0"))
            count = int(request.url.params.get("count", "2"))
            seen_start_indices.append(start)
            return httpx.Response(
                200,
                json={"type": "FeatureCollection", "features": features[start : start + count]},
            )

        # Intentionally set max_pages=1 while streaming 5 records (3 pages) via sync_geo_layer
        config = GeoClientConfig(
            base_url="https://car-stream.test/ows",
            page_size=2,
            max_pages=1,
            max_retries=0,
        )
        progress_events: list[GeoLayerBatchProgress] = []
        with SicarCarClient(config=config, transport=httpx.MockTransport(wfs_handler)) as client:
            with self.assertRaises(GeoLayerRequestError) as ctx_partial:
                sync_geo_layer(
                    client,
                    query=GeoLayerQuery(state_uf="RO", start_index=2),
                    deactivate_missing=True,
                )
            self.assertEqual(ctx_partial.exception.code, "partial_sync_cannot_deactivate")

            res = sync_geo_layer(
                client,
                query=GeoLayerQuery(state_uf="RO"),
                deactivate_missing=True,
                progress_callback=progress_events.append,
            )

        self.assertEqual(seen_start_indices, [0, 2, 4])
        self.assertEqual(res.fetched_count, 5)
        self.assertEqual(res.created_count, 5)
        self.assertEqual(res.deactivated_count, 1)
        self.assertEqual(len(progress_events), 3)
        self.assertEqual([ev.total_fetched for ev in progress_events], [2, 4, 5])
        self.assertFalse(
            ReferenceGeoLayerPolygon.objects.get(layer="car", external_id="RO-STALE-OLD").is_active
        )

        # Test start_index resuming skips earlier records cleanly
        seen_start_indices.clear()
        with SicarCarClient(config=config, transport=httpx.MockTransport(wfs_handler)) as client_resume:
            res_resume = sync_geo_layer(
                client_resume,
                query=GeoLayerQuery(state_uf="RO", start_index=4),
            )
        self.assertEqual(seen_start_indices, [4])
        self.assertEqual(res_resume.fetched_count, 1)
        self.assertEqual(res_resume.updated_count, 1)

        # CLI --file streams in chunks with live stdout progress & rejects bad --start-index combinations
        multi_payload = {"type": "FeatureCollection", "features": features[:3]}
        cli_out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp_dir:
            file_path = Path(tmp_dir) / "car_stream.geojson"
            file_path.write_text(json.dumps(multi_payload), encoding="utf-8")
            with patch("geomonitoring.services.layer_sync.BATCH_WRITE_SIZE", 2):
                call_command(
                    "sync_geo_layers",
                    "--layer",
                    "car",
                    "--uf",
                    "RO",
                    "--file",
                    str(file_path),
                    stdout=cli_out,
                )
        output_text = cli_out.getvalue()
        self.assertIn("[car (RO)] lote 1: +2 feições", output_text)
        self.assertIn("[car (RO)] lote 2: +1 feições", output_text)
        self.assertIn("[car] importados=3", output_text)

        with self.assertRaises(CommandError):
            call_command("sync_geo_layers", "--all", "--start-index", "100")
