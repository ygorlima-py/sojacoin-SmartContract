"""Tests for geospatial upload parsing and external GeoJSON validation services."""

from decimal import Decimal
import io
import json
from pathlib import Path
import subprocess
import tempfile
import zipfile

from django.contrib.gis.geos import MultiPolygon
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from geomonitoring.exceptions import GeoImportError
from geomonitoring.models import FieldPlot
from geomonitoring.services.geo_import import (
    iter_geo_file_batches,
    parse_geo_file,
    parse_geojson_payload,
)

# Sample agricultural coordinates in Sorriso/Sinop (MT), ~100 ha squares
PLOT_A_RING = [
    [-55.5000, -11.8000],
    [-55.4900, -11.8000],
    [-55.4900, -11.8100],
    [-55.5000, -11.8100],
    [-55.5000, -11.8000],
]
PLOT_B_RING_3D = [
    [-55.4800, -11.8000, 380.5],
    [-55.4750, -11.8000, 380.5],
    [-55.4750, -11.8050, 380.5],
    [-55.4800, -11.8050, 380.5],
    [-55.4800, -11.8000, 380.5],
]


def _make_geojson_bytes(features: list[dict]) -> bytes:
    payload = {
        "type": "FeatureCollection",
        "features": features,
    }
    return json.dumps(payload).encode("utf-8")


def _make_kml_bytes() -> bytes:
    return (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<kml xmlns="http://www.opengis.net/kml/2.2">\n'
        b"  <Document>\n"
        b"    <Placemark>\n"
        b"      <name>Sede Fazenda</name>\n"
        b"      <Point><coordinates>-55.505,-11.805,0</coordinates></Point>\n"
        b"    </Placemark>\n"
        b"    <Placemark>\n"
        b"      <name>Talhao KML 01</name>\n"
        b"      <Polygon>\n"
        b"        <outerBoundaryIs><LinearRing><coordinates>\n"
        b"          -55.5000,-11.8000,350 -55.4900,-11.8000,350 "
        b"          -55.4900,-11.8100,350 -55.5000,-11.8100,350 "
        b"          -55.5000,-11.8000,350\n"
        b"        </coordinates></LinearRing></outerBoundaryIs>\n"
        b"      </Polygon>\n"
        b"    </Placemark>\n"
        b"  </Document>\n"
        b"</kml>\n"
    )


def _make_kmz_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("__MACOSX/._doc.kml", b"appledouble-junk")
        zf.writestr(
            "doc.kml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
                "<Placemark><name>Talhao KMZ A</name><Polygon><outerBoundaryIs><LinearRing>"
                "<coordinates>-55.50,-11.80,0 -55.49,-11.80,0 -55.49,-11.81,0 -55.50,-11.81,0 -55.50,-11.80,0</coordinates>"
                "</LinearRing></outerBoundaryIs></Polygon></Placemark>"
                "<Placemark><name>Talhao KMZ B</name><Polygon><outerBoundaryIs><LinearRing>"
                "<coordinates>-55.48,-11.80,0 -55.47,-11.80,0 -55.47,-11.81,0 -55.48,-11.81,0 -55.48,-11.80,0</coordinates>"
                "</LinearRing></outerBoundaryIs></Polygon></Placemark>"
                "</Document></kml>"
            ),
        )
    return buffer.getvalue()


def _build_shapefile_zip_bytes(
    *,
    target_srs: str = "EPSG:31981",
    mixed_case_sidecars: bool = True,
    include_prj: bool = True,
    include_dbf: bool = True,
) -> bytes:
    features = [
        {
            "type": "Feature",
            "properties": {"Talhao": "Pivo Norte"},
            "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]},
        },
    ]
    with tempfile.TemporaryDirectory(prefix="test_shp_") as tmp_dir_name:
        tmp_dir = Path(tmp_dir_name)
        src_geojson = tmp_dir / "source.geojson"
        src_geojson.write_bytes(_make_geojson_bytes(features))

        shp_dir = tmp_dir / "out"
        shp_dir.mkdir()
        shp_path = shp_dir / "talhao.shp"
        subprocess.run(
            [
                "ogr2ogr",
                "-f",
                "ESRI Shapefile",
                "-t_srs",
                target_srs,
                str(shp_path),
                str(src_geojson),
            ],
            check=True,
            capture_output=True,
        )

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in shp_dir.iterdir():
                ext = item.suffix.lower()
                if ext == ".prj" and not include_prj:
                    continue
                if ext == ".dbf" and not include_dbf:
                    continue
                if mixed_case_sidecars:
                    # Simulate Windows/QGIS mixed-case filenames inside a nested folder
                    arcname = f"fazenda/{item.stem.upper() if ext == '.shp' else item.stem}{ext.upper() if ext in ('.shp', '.shx') else ext}"
                else:
                    arcname = f"fazenda/{item.name}"
                zf.writestr(arcname, item.read_bytes())

        return zip_buffer.getvalue()


class GeoImportServiceTest(TestCase):
    """Covers single/batch uploads, CRS conversion, Pydantic GeoJSON validation, and security checks."""

    def test_parse_single_plot_geojson_returns_one_plot(self) -> None:
        raw = _make_geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"name": "Talhão Sede", "cultura": "Soja"},
                    "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]},
                }
            ]
        )
        upload = SimpleUploadedFile("talhao_sede.geojson", raw, content_type="application/geo+json")

        result = parse_geo_file(upload)

        self.assertEqual(result.source_format, FieldPlot.SourceFormat.GEOJSON)
        self.assertEqual(result.filename, "talhao_sede.geojson")
        self.assertEqual(result.plot_count, 1)
        self.assertFalse(result.is_batch)
        plot = result.plots[0]
        self.assertEqual(plot.index, 1)
        self.assertEqual(plot.suggested_name, "Talhão Sede")
        self.assertEqual(plot.attributes["cultura"], "Soja")
        self.assertIsInstance(plot.geom, MultiPolygon)
        self.assertEqual(plot.geom.srid, 4326)
        self.assertFalse(plot.geom.hasz)
        self.assertGreater(plot.area_ha, Decimal("110.0000"))
        self.assertLess(plot.area_ha, Decimal("130.0000"))
        self.assertEqual(result.total_area_ha, plot.area_ha)

    def test_parse_multi_feature_geojson_returns_separate_plots_and_ignores_points(self) -> None:
        raw = _make_geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"name": "Sede (Ponto)"},
                    "geometry": {"type": "Point", "coordinates": [-55.5, -11.8]},
                },
                {
                    "type": "Feature",
                    "properties": {"nm_talhao": "Talhão 01"},
                    "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]},
                },
                {
                    "type": "Feature",
                    "properties": {"Talhão": "Talhão 02 (3D)"},
                    "geometry": {"type": "Polygon", "coordinates": [PLOT_B_RING_3D]},
                },
            ]
        )
        upload = SimpleUploadedFile("fazenda_lote.geojson", raw, content_type="application/json")

        result = parse_geo_file(upload)

        self.assertEqual(result.plot_count, 2)
        self.assertTrue(result.is_batch)
        self.assertEqual(result.plots[0].suggested_name, "Talhão 01")
        self.assertEqual(result.plots[1].suggested_name, "Talhão 02 (3D)")
        self.assertFalse(result.plots[1].geom.hasz)
        self.assertEqual(
            result.total_area_ha,
            result.plots[0].area_ha + result.plots[1].area_ha,
        )

    def test_parse_kml_strips_altitude_and_skips_point_placemarks(self) -> None:
        upload = SimpleUploadedFile("talhao.kml", _make_kml_bytes(), content_type="application/vnd.google-earth.kml+xml")

        result = parse_geo_file(upload)

        self.assertEqual(result.source_format, FieldPlot.SourceFormat.KML)
        self.assertEqual(result.plot_count, 1)
        self.assertEqual(result.plots[0].suggested_name, "Talhao KML 01")
        self.assertFalse(result.plots[0].geom.hasz)
        self.assertEqual(result.plots[0].geom.srid, 4326)

    def test_parse_kmz_extracts_doc_kml_and_returns_multiple_plots(self) -> None:
        upload = SimpleUploadedFile("talhoes.kmz", _make_kmz_bytes(), content_type="application/vnd.google-earth.kmz")

        result = parse_geo_file(upload)

        self.assertEqual(result.source_format, FieldPlot.SourceFormat.KMZ)
        self.assertEqual(result.plot_count, 2)
        self.assertTrue(result.is_batch)
        self.assertEqual([plot.suggested_name for plot in result.plots], ["Talhao KMZ A", "Talhao KMZ B"])

    def test_parse_shapefile_zip_reprojects_sirgas_utm_and_handles_mixed_case_sidecars(self) -> None:
        shp_zip = _build_shapefile_zip_bytes(target_srs="EPSG:31981", mixed_case_sidecars=True)
        upload = SimpleUploadedFile("talhao_utm.zip", shp_zip, content_type="application/zip")

        result = parse_geo_file(upload)

        self.assertEqual(result.source_format, FieldPlot.SourceFormat.SHAPEFILE)
        self.assertEqual(result.plot_count, 1)
        plot = result.plots[0]
        self.assertEqual(plot.suggested_name, "Pivo Norte")
        self.assertEqual(plot.geom.srid, 4326)
        self.assertGreater(plot.area_ha, Decimal("110.0000"))
        self.assertLess(plot.area_ha, Decimal("130.0000"))

    def test_parse_geojson_payload_validates_single_feature_and_raw_geometry(self) -> None:
        feature_payload = {
            "type": "Feature",
            "properties": {"nome": "Desenho Mapa"},
            "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]},
        }
        result = parse_geojson_payload(json.dumps(feature_payload))
        self.assertEqual(result.source_format, FieldPlot.SourceFormat.DRAWN)
        self.assertEqual(result.plot_count, 1)
        self.assertEqual(result.plots[0].suggested_name, "Desenho Mapa")

        raw_geom_payload = {"type": "Polygon", "coordinates": [PLOT_A_RING]}
        raw_result = parse_geojson_payload(raw_geom_payload)
        self.assertEqual(raw_result.plot_count, 1)

    def test_parse_geojson_payload_rejects_invalid_json_or_schema(self) -> None:
        with self.assertRaises(GeoImportError) as bad_json_ctx:
            parse_geojson_payload("{not-json")
        self.assertEqual(bad_json_ctx.exception.code, "invalid_json")

        with self.assertRaises(GeoImportError) as bad_schema_ctx:
            parse_geojson_payload({"type": "Polygon"})
        self.assertEqual(bad_schema_ctx.exception.code, "invalid_geojson_schema")

    def test_rejects_unsupported_extension_and_empty_file(self) -> None:
        bad_ext = SimpleUploadedFile("talhoes.csv", b"a,b\n1,2\n")
        with self.assertRaises(GeoImportError) as ctx_ext:
            parse_geo_file(bad_ext)
        self.assertEqual(ctx_ext.exception.code, "unsupported_extension")

        empty = SimpleUploadedFile("vazio.geojson", b"")
        with self.assertRaises(GeoImportError) as ctx_empty:
            parse_geo_file(empty)
        self.assertEqual(ctx_empty.exception.code, "empty_file")

    @override_settings(GEOMONITORING_MAX_GEO_FILE_SIZE=64)
    def test_rejects_file_exceeding_configured_max_size(self) -> None:
        oversized = SimpleUploadedFile("grande.geojson", b"{}" * 100)
        with self.assertRaises(GeoImportError) as ctx:
            parse_geo_file(oversized)
        self.assertEqual(ctx.exception.code, "file_too_large")

    def test_rejects_zip_path_traversal_corrupted_zip_and_incomplete_shapefile(self) -> None:
        corrupted = SimpleUploadedFile("broken.zip", b"not-a-zip")
        with self.assertRaises(GeoImportError) as ctx_corrupt:
            parse_geo_file(corrupted)
        self.assertEqual(ctx_corrupt.exception.code, "corrupted_archive")

        traversal_buf = io.BytesIO()
        with zipfile.ZipFile(traversal_buf, "w") as zf:
            zf.writestr("../../outside.shp", b"evil")
        traversal_upload = SimpleUploadedFile("evil.zip", traversal_buf.getvalue())
        with self.assertRaises(GeoImportError) as ctx_trav:
            parse_geo_file(traversal_upload)
        self.assertEqual(ctx_trav.exception.code, "unsafe_archive_path")

        incomplete_shp = _build_shapefile_zip_bytes(include_dbf=False)
        incomplete_upload = SimpleUploadedFile("no_dbf.zip", incomplete_shp)
        with self.assertRaises(GeoImportError) as ctx_inc:
            parse_geo_file(incomplete_upload)
        self.assertEqual(ctx_inc.exception.code, "incomplete_shapefile")

    def test_rejects_projected_shapefile_without_prj(self) -> None:
        no_prj_zip = _build_shapefile_zip_bytes(target_srs="EPSG:31981", include_prj=False)
        upload = SimpleUploadedFile("sem_prj.zip", no_prj_zip)
        with self.assertRaises(GeoImportError) as ctx:
            parse_geo_file(upload)
        self.assertEqual(ctx.exception.code, "missing_crs")

    def test_rejects_point_only_file_and_too_many_plots(self) -> None:
        points_only = _make_geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"name": "Ponto"},
                    "geometry": {"type": "Point", "coordinates": [-55.5, -11.8]},
                }
            ]
        )
        with self.assertRaises(GeoImportError) as ctx_no_poly:
            parse_geo_file(SimpleUploadedFile("pontos.geojson", points_only))
        self.assertEqual(ctx_no_poly.exception.code, "no_polygons_found")

        two_plots = _make_geojson_bytes(
            [
                {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]}},
                {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [PLOT_B_RING_3D]}},
            ]
        )
        with override_settings(GEOMONITORING_MAX_PLOTS_PER_UPLOAD=1):
            with self.assertRaises(GeoImportError) as ctx_limit:
                parse_geo_file(SimpleUploadedFile("dois.geojson", two_plots))
            self.assertEqual(ctx_limit.exception.code, "too_many_plots")

    def test_repairs_minor_self_intersection_and_rejects_degenerate_ring_with_domain_error(self) -> None:
        # Bow-tie / crossed corner near Rondônia coordinates: GEOS marks it invalid pre-buffer(0)
        bowtie_ring = [
            [-63.1700, -9.2500],
            [-63.1600, -9.2500],
            [-63.1700, -9.2600],
            [-63.1600, -9.2600],
            [-63.1700, -9.2500],
        ]
        repaired_geojson = _make_geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"name": "Talhão RO Autointerseção"},
                    "geometry": {"type": "Polygon", "coordinates": [bowtie_ring]},
                }
            ]
        )
        result = parse_geo_file(SimpleUploadedFile("ro_bowtie.geojson", repaired_geojson))
        self.assertEqual(result.plot_count, 1)
        self.assertTrue(result.plots[0].geom.valid)
        self.assertGreater(result.plots[0].area_ha, Decimal("0.0000"))

        # Collinear polygon collapses under buffer(0) and must raise GeoImportError, never raw ValidationError
        collinear_ring = [
            [-63.1700, -9.2500],
            [-63.1650, -9.2500],
            [-63.1600, -9.2500],
            [-63.1700, -9.2500],
        ]
        degenerate_geojson = _make_geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"name": "Linha Degenerada"},
                    "geometry": {"type": "Polygon", "coordinates": [collinear_ring]},
                }
            ]
        )
        with self.assertRaises(GeoImportError) as ctx_deg:
            parse_geo_file(SimpleUploadedFile("degenerate.geojson", degenerate_geojson))
        self.assertEqual(ctx_deg.exception.code, "invalid_geometry")

    def test_iter_geo_file_batches_streams_chunks_and_skips_bad_reference_geometries(self) -> None:
        collinear_ring = [
            [-63.1700, -9.2500],
            [-63.1650, -9.2500],
            [-63.1600, -9.2500],
            [-63.1700, -9.2500],
        ]
        stream_geojson = _make_geojson_bytes(
            [
                {"type": "Feature", "properties": {"cod_imovel": "CAR-1"}, "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]}},
                {"type": "Feature", "properties": {"cod_imovel": "CAR-BAD"}, "geometry": {"type": "Polygon", "coordinates": [collinear_ring]}},
                {"type": "Feature", "properties": {"cod_imovel": "CAR-2"}, "geometry": {"type": "Polygon", "coordinates": [PLOT_B_RING_3D]}},
                {"type": "Feature", "properties": {"cod_imovel": "CAR-3"}, "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]}},
            ]
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            geojson_path = Path(tmp_dir) / "bulk_ro.geojson"
            geojson_path.write_bytes(stream_geojson)

            with override_settings(GEOMONITORING_MAX_PLOTS_PER_UPLOAD=1):
                batches = list(
                    iter_geo_file_batches(
                        geojson_path,
                        batch_size=2,
                        skip_invalid_geometries=True,
                    )
                )

        self.assertEqual([len(chunk) for _name, chunk in batches], [2, 1])
        self.assertEqual(batches[0][0], "bulk_ro.geojson")
        self.assertEqual([p.attributes["cod_imovel"] for _n, c in batches for p in c], ["CAR-1", "CAR-2", "CAR-3"])

    def test_iter_geo_file_batches_reads_geopackage_direct_and_zipped(self) -> None:
        payload = _make_geojson_bytes(
            [
                {
                    "type": "Feature",
                    "properties": {"cod_imovel": "RO-1100155-GPKG1", "nom_imovel": "Fazenda GPKG"},
                    "geometry": {"type": "Polygon", "coordinates": [PLOT_A_RING]},
                },
                {
                    "type": "Feature",
                    "properties": {"cod_imovel": "RO-1100155-GPKG2", "nom_imovel": "Fazenda GPKG 2"},
                    "geometry": {"type": "Polygon", "coordinates": [PLOT_B_RING_3D]},
                },
            ]
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            src_geojson = tmp_path / "car_ro.geojson"
            gpkg_path = tmp_path / "AREA_IMOVEL_RO.gpkg"
            zip_path = tmp_path / "AREA_IMOVEL_RO_gpkg.zip"
            src_geojson.write_bytes(payload)

            subprocess.run(
                ["ogr2ogr", "-f", "GPKG", str(gpkg_path), str(src_geojson)],
                check=True,
                capture_output=True,
            )
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.write(gpkg_path, arcname="AREA_IMOVEL_RO.gpkg")

            # Direct .gpkg streaming
            direct_batches = list(iter_geo_file_batches(gpkg_path, batch_size=1))
            self.assertEqual(len(direct_batches), 2)
            self.assertEqual(
                [p.attributes["cod_imovel"] for _n, chunk in direct_batches for p in chunk],
                ["RO-1100155-GPKG1", "RO-1100155-GPKG2"],
            )

            # Zipped .gpkg streaming
            zipped_batches = list(iter_geo_file_batches(zip_path, batch_size=10))
            self.assertEqual(len(zipped_batches), 1)
            self.assertEqual(len(zipped_batches[0][1]), 2)
