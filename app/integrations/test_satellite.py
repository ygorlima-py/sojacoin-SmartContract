"""Unit tests for typed satellite contracts and `GoogleEarthEngineConnector`."""

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from geomonitoring.types import (
    FarmClimatePayload,
    OpticalObservationPayload,
    PlotLandUseHistoryPayload,
    SarObservationPayload,
    SatelliteDateRange,
    SatelliteFarmPointTarget,
    SatellitePlotTarget,
    SatelliteProvider,
    SatelliteProviderConfig,
)
from integrations.satellite import (
    GoogleEarthEngineConnector,
    _compute_dp_rvi,
    _evaluate_eudr_summary,
    _linear_to_db,
    _summarize_land_use_year,
)
from integrations.satellite_types import (
    LandUseYearPayload,
    SatelliteConfigurationError,
    SatellitePayloadError,
    SatelliteUnavailableError,
)

SAMPLE_POLYGON = {
    "type": "Polygon",
    "coordinates": [
        [
            [-62.10, -10.80],
            [-62.09, -10.80],
            [-62.09, -10.81],
            [-62.10, -10.81],
            [-62.10, -10.80],
        ]
    ],
}


def _leaf_query(info_value):
    """Create a terminal mock query whose `.getInfo()` returns `info_value`."""
    leaf = MagicMock()
    leaf.getInfo.return_value = info_value
    return leaf


def _make_fake_ee(
    *,
    s2_size: int = 1,
    s2_fc: dict | None = None,
    s1_size: int = 1,
    s1_fc: dict | None = None,
    mb_bands: list[str] | None = None,
    mb_fc: dict | None = None,
    chirps_size: int = 1,
    chirps_fc: dict | None = None,
    era5_size: int = 1,
    era5_fc: dict | None = None,
) -> MagicMock:
    """Build a lightweight chainable fake `ee` module for offline unit tests."""
    ee = MagicMock()

    def _query_obj(info_value, fc_value=None):
        obj = MagicMock()
        obj.getInfo.return_value = info_value
        obj.size.return_value = _leaf_query(info_value)
        obj.filterBounds.return_value = obj
        obj.filterDate.return_value = obj
        obj.filter.return_value = obj
        obj.linkCollection.return_value = obj
        obj.map.return_value = obj
        obj.qualityMosaic.return_value = obj
        obj.select.return_value = obj
        obj.mask.return_value = obj
        obj.gte.return_value = obj
        obj.And.return_value = obj
        obj.rename.return_value = obj
        obj.updateMask.return_value = obj
        obj.addBands.return_value = obj
        obj.sort.return_value = obj
        obj.first.return_value = obj
        obj.get.return_value = _leaf_query("S2A_MSIL2A_20251205")
        obj.sum.return_value = obj
        obj.mean.return_value = obj
        obj.min.return_value = obj
        obj.max.return_value = obj
        obj.multiply.return_value = obj
        obj.subtract.return_value = obj
        obj.divide.return_value = obj
        if fc_value is not None:
            obj.reduceRegions.return_value = _leaf_query(fc_value)
            obj.flatten.return_value = _leaf_query(fc_value)
        return obj

    s2_col = _query_obj(s2_size, s2_fc or {"features": []})
    cs_col = _query_obj(s2_size)
    s1_col = _query_obj(s1_size, s1_fc or {"features": []})
    chirps_col = _query_obj(chirps_size, chirps_fc or {"features": []})
    era5_col = _query_obj(era5_size, era5_fc or {"features": []})

    mb_img = MagicMock()
    mb_img.bandNames.return_value = _leaf_query(mb_bands or ["classification_2020", "classification_2023"])
    mb_img.select.return_value.reduceRegions.return_value = _leaf_query(mb_fc or {"features": []})

    def _image_collection(collection_id: str):
        mapping = {
            "COPERNICUS/S2_SR_HARMONIZED": s2_col,
            "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED": cs_col,
            "COPERNICUS/S1_GRD_FLOAT": s1_col,
            "UCSB-CHG/CHIRPS/DAILY": chirps_col,
            "ECMWF/ERA5_LAND/DAILY_AGGR": era5_col,
        }
        return mapping[collection_id]

    ee.ImageCollection.side_effect = _image_collection
    ee.Image.return_value = mb_img
    ee.Image.cat.return_value.reduceRegions.return_value = _leaf_query(era5_fc or {"features": []})

    geom = MagicMock()
    geom.buffer.return_value = geom
    geom.area.return_value = geom
    geom.divide.return_value = geom
    geom.gt.return_value = geom
    geom.And.return_value = geom
    geom.gte.return_value = geom
    geom.max.return_value = geom
    geom.bounds.return_value = geom
    ee.Geometry.return_value = geom
    ee.Geometry.Point.return_value = geom

    fc = MagicMock()
    fc.geometry.return_value = geom
    ee.FeatureCollection.return_value = fc
    return ee


class SatelliteHelperTests(SimpleTestCase):
    """Tests for SAR conversions, MapBiomas aggregation, and EUDR evaluation."""

    def test_protocol_conformance_and_input_validation(self):
        connector = GoogleEarthEngineConnector(ee_module=_make_fake_ee())
        self.assertIsInstance(connector, SatelliteProvider)

        with self.assertRaises(ValueError):
            SatelliteDateRange(start_date=date(2025, 12, 10), end_date=date(2025, 12, 1))

        with self.assertRaises(ValueError):
            SatellitePlotTarget(plot_id="1", geojson_geometry={"type": "Point", "coordinates": [0, 0]})

        with self.assertRaises(ValueError):
            SatelliteFarmPointTarget(farm_id="1", latitude=95.0, longitude=-60.0)

    def test_sar_linear_conversions(self):
        self.assertEqual(_linear_to_db(0.1), Decimal("-10.0000"))
        self.assertEqual(_linear_to_db(1.0), Decimal("0.0000"))
        self.assertIsNone(_linear_to_db(0.0))
        self.assertIsNone(_linear_to_db(-0.5))
        self.assertEqual(_compute_dp_rvi(0.20, 0.05), Decimal("0.8000"))
        self.assertIsNone(_compute_dp_rvi(0.0, 0.0))

    def test_mapbiomas_bucket_and_eudr_conversion_alert(self):
        y2020 = _summarize_land_use_year(2020, {"3": 60, "15": 40}, scale_m=30)
        y2023 = _summarize_land_use_year(2023, {"3": 20, "39": 50, "15": 30}, scale_m=30)

        self.assertEqual(y2020.native_veg_pct, Decimal("60.00"))
        self.assertEqual(y2020.pasture_pct, Decimal("40.00"))
        self.assertEqual(y2023.agriculture_pct, Decimal("50.00"))

        baseline, latest_year, latest_pct, loss_pct, alert = _evaluate_eudr_summary([y2020, y2023])
        self.assertEqual(baseline, Decimal("60.00"))
        self.assertEqual(latest_year, 2023)
        self.assertEqual(latest_pct, Decimal("20.00"))
        self.assertEqual(loss_pct, Decimal("40.00"))
        self.assertTrue(alert)


class GoogleEarthEngineConnectorTests(SimpleTestCase):
    """Tests for `GoogleEarthEngineConnector` credential validation and extraction flows."""

    def test_missing_or_invalid_key_file_raises_configuration_error(self):
        conn = GoogleEarthEngineConnector(SatelliteProviderConfig(key_path=""))
        with self.assertRaises(SatelliteConfigurationError):
            conn._load_service_account_metadata()

        conn_missing = GoogleEarthEngineConnector(
            SatelliteProviderConfig(key_path="/tmp/nonexistent-gee-key.json")
        )
        with self.assertRaises(SatelliteConfigurationError):
            conn_missing._load_service_account_metadata()

        with tempfile.NamedTemporaryFile("w", suffix=".json") as tmp:
            tmp.write(json.dumps({"client_email": "svc@example.iam.gserviceaccount.com"}))
            tmp.flush()
            conn_incomplete = GoogleEarthEngineConnector(SatelliteProviderConfig(key_path=tmp.name))
            with self.assertRaises(SatelliteConfigurationError):
                conn_incomplete._load_service_account_metadata()

    def test_reads_valid_service_account_metadata(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as tmp:
            tmp.write(
                json.dumps(
                    {
                        "client_email": "sojacoin@sojacoin-ndvi.iam.gserviceaccount.com",
                        "project_id": "sojacoin-ndvi",
                    }
                )
            )
            tmp.flush()
            conn = GoogleEarthEngineConnector(SatelliteProviderConfig(key_path=tmp.name))
            email, project_id = conn._load_service_account_metadata()

        self.assertEqual(email, "sojacoin@sojacoin-ndvi.iam.gserviceaccount.com")
        self.assertEqual(project_id, "sojacoin-ndvi")

    def test_fetch_optical_observations_validates_payload_and_empty_windows(self):
        target = SatellitePlotTarget(plot_id="42", geojson_geometry=SAMPLE_POLYGON)
        window = SatelliteDateRange(date(2025, 12, 1), date(2025, 12, 7))

        fake_ee = _make_fake_ee(
            s2_size=2,
            s2_fc={
                "features": [
                    {
                        "properties": {
                            "plot_id": "42",
                            "buffer_applied_m": -15.0,
                            "clear_flag_count": 200,
                            "clear_flag_mean": 0.90,
                            "acq_ms_p50": 1764892800000,
                            "ndvi_count": 180,
                            "ndvi_mean": 0.7812,
                            "ndvi_stdDev": 0.0411,
                            "ndvi_p10": 0.7100,
                            "ndvi_p50": 0.7850,
                            "ndvi_p90": 0.8300,
                            "ndre_mean": 0.5120,
                            "evi_mean": 0.6200,
                            "ndmi_mean": 0.3400,
                            "bsi_mean": -0.3100,
                            "nbr_mean": 0.6400,
                        }
                    }
                ]
            },
        )
        conn = GoogleEarthEngineConnector(ee_module=fake_ee)
        rows = conn.fetch_optical_observations([target], window)
        self.assertEqual(len(rows), 1)
        self.assertIsInstance(rows[0], OpticalObservationPayload)
        self.assertEqual(rows[0].plot_id, "42")
        self.assertEqual(rows[0].valid_pixel_pct, Decimal("90.00"))
        self.assertEqual(rows[0].valid_pixels, 180)
        self.assertEqual(rows[0].total_pixels, 200)
        self.assertEqual(rows[0].ndvi.mean, Decimal("0.7812"))
        self.assertEqual(rows[0].ndre.mean, Decimal("0.5120"))
        self.assertEqual(rows[0].acquired_date, date(2025, 12, 5))

        empty_conn = GoogleEarthEngineConnector(ee_module=_make_fake_ee(s2_size=0))
        empty_rows = empty_conn.fetch_optical_observations([target], window)
        self.assertEqual(len(empty_rows), 1)
        self.assertEqual(empty_rows[0].valid_pixel_pct, Decimal("0.00"))
        self.assertIsNone(empty_rows[0].ndvi.mean)

        with self.assertRaises(SatellitePayloadError):
            conn.fetch_optical_observations([target], window, cloud_score_threshold=1.5)

    def test_fetch_sar_observations_separates_orbits_and_deduplicates(self):
        target = SatellitePlotTarget(plot_id="42", geojson_geometry=SAMPLE_POLYGON)
        window = SatelliteDateRange(date(2025, 12, 1), date(2025, 12, 14))
        fake_ee = _make_fake_ee(
            s1_size=2,
            s1_fc={
                "features": [
                    {
                        "properties": {
                            "plot_id": "42",
                            "orbit_pass": "DESCENDING",
                            "relative_orbit_number": 127,
                            "scene_id": "S1A_1",
                            "time_start": 1764892800000,
                            "VV_mean": 0.1,
                            "VH_mean": 0.01,
                            "VH_count": 50,
                        }
                    },
                    {
                        "properties": {
                            "plot_id": "42",
                            "orbit_pass": "DESCENDING",
                            "relative_orbit_number": 127,
                            "scene_id": "S1A_2",
                            "time_start": 1764892800000,
                            "VV_mean": 0.1,
                            "VH_mean": 0.02,
                            "VH_count": 120,
                        }
                    },
                    {
                        "properties": {
                            "plot_id": "42",
                            "orbit_pass": "ASCENDING",
                            "relative_orbit_number": 54,
                            "scene_id": "S1A_3",
                            "time_start": 1765065600000,
                            "VV_mean": 0.15,
                            "VH_mean": 0.03,
                            "VH_count": 100,
                        }
                    },
                ]
            },
        )
        conn = GoogleEarthEngineConnector(ee_module=fake_ee)
        rows = conn.fetch_sar_observations([target], window)
        self.assertEqual(len(rows), 2)
        self.assertIsInstance(rows[0], SarObservationPayload)
        self.assertEqual(rows[0].orbit_pass, "DESCENDING")
        self.assertEqual(rows[0].scene_id, "S1A_2")
        self.assertEqual(rows[0].vv_db, Decimal("-10.0000"))
        self.assertEqual(rows[0].vh_vv_diff_db, rows[0].vh_db - rows[0].vv_db)
        self.assertEqual(rows[1].orbit_pass, "ASCENDING")

    def test_fetch_land_use_and_farm_climate_and_ee_error_mapping(self):
        plot_target = SatellitePlotTarget(plot_id="42", geojson_geometry=SAMPLE_POLYGON)
        farm_target = SatelliteFarmPointTarget(farm_id="7", latitude=-10.8, longitude=-62.1)
        window = SatelliteDateRange(date(2025, 12, 1), date(2025, 12, 7))

        fake_ee = _make_fake_ee(
            mb_bands=["classification_2020", "classification_2023"],
            mb_fc={
                "features": [
                    {
                        "properties": {
                            "plot_id": "42",
                            "classification_2020": {"3": 70, "15": 30},
                            "classification_2023": {"3": 20, "39": 80},
                        }
                    }
                ]
            },
            chirps_size=5,
            chirps_fc={"features": [{"properties": {"farm_id": "7", "mean": 84.5}}]},
            era5_size=5,
            era5_fc={
                "features": [
                    {
                        "properties": {
                            "farm_id": "7",
                            "rain_era5_mm": 79.2,
                            "temp_mean_c": 26.4,
                            "temp_min_c": 21.1,
                            "temp_max_c": 32.8,
                            "evaporation_era5_mm": 24.3,
                        }
                    }
                ]
            },
        )
        conn = GoogleEarthEngineConnector(ee_module=fake_ee)

        land_use = conn.fetch_land_use_history([plot_target], years=[2020, 2023])
        self.assertEqual(len(land_use), 1)
        self.assertIsInstance(land_use[0], PlotLandUseHistoryPayload)
        self.assertTrue(land_use[0].eudr_conversion_alert)
        self.assertEqual(land_use[0].post_2020_native_veg_loss_pct, Decimal("50.00"))

        climate = conn.fetch_farm_climate([farm_target], window)
        self.assertEqual(len(climate), 1)
        self.assertIsInstance(climate[0], FarmClimatePayload)
        self.assertEqual(climate[0].rain_chirps_mm, Decimal("84.50"))
        self.assertEqual(climate[0].temp_max_c, Decimal("32.80"))

        failing_ee = _make_fake_ee()
        failing_ee.ImageCollection.side_effect = RuntimeError("quota exceeded")
        failing_conn = GoogleEarthEngineConnector(ee_module=failing_ee)
        with self.assertRaises(SatelliteUnavailableError):
            failing_conn.fetch_optical_observations([plot_target], window)
