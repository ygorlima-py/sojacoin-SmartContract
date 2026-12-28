"""Unit, analytical, and multi-tenant security tests for ``GeomonitoringToolkit``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Polygon
from django.test import TestCase
from django.utils import timezone

from agents.exceptions import (
    DEFAULT_NOT_FOUND_MESSAGE,
    AgentNotFoundError,
    AgentUnsupportedOperationError,
    AgentValidationError,
)
from agents.runtime import load_execution_context
from agents.toolkits import GeomonitoringToolkit
from companies.models import Company, CompanyMembership, MembershipRole, Unit, UnitAccess
from companies.services.ownership import transfer_user_portfolio
from companies.services.workspaces import create_personal_workspace
from geomonitoring.models import (
    ComplianceCheck,
    FarmProperty,
    FieldPlot,
    PlotInsight,
    PlotLandUseHistory,
    PlotOpticalObservation,
    PlotSarObservation,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant

UserModel = get_user_model()


def _square_multipolygon(lon_offset: float = 0.0):
    base_lon = -55.70 + lon_offset
    return normalize_to_multipolygon(
        Polygon(
            (
                (base_lon, -12.50),
                (base_lon + 0.005, -12.50),
                (base_lon + 0.005, -12.495),
                (base_lon, -12.495),
                (base_lon, -12.50),
            )
        )
    )


class GeomonitoringToolkitTests(TestCase):
    """Verify scope isolation, Personal masking, portfolio transfer, and analytics outputs."""

    def setUp(self) -> None:
        self.admin = UserModel.objects.create_user(username="geo_tk_admin", password="secret")
        self.branch_user = UserModel.objects.create_user(username="geo_tk_branch", password="secret")
        self.owner_a = UserModel.objects.create_user(username="geo_tk_owner_a", password="secret")
        self.owner_b = UserModel.objects.create_user(username="geo_tk_owner_b", password="secret")
        self.outsider = UserModel.objects.create_user(username="geo_tk_outsider", password="secret")
        self.personal_user = UserModel.objects.create_user(
            username="geo_tk_personal",
            first_name="Produtor",
            last_name="Individual",
            password="secret",
        )

        self.company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Revenda Geo S.A.",
            trade_name="Revenda Geo",
            cnpj="12345678000195",
            active=True,
        )
        self.other_company = Company.objects.create(
            workspace_type=Company.WorkspaceType.COMPANY,
            legal_name="Concorrente Geo S.A.",
            cnpj="98765432000110",
            active=True,
        )
        self.personal_company, self.m_personal = create_personal_workspace(
            user=self.personal_user
        )

        self.unit_a = Unit.objects.create(
            company=self.company,
            name="Filial Sorriso",
            code="GEO-SOR",
            cnpj="12345678000276",
            active=True,
        )
        self.unit_b = Unit.objects.create(
            company=self.company,
            name="Filial Sinop",
            code="GEO-SNP",
            cnpj="12345678000357",
            active=True,
        )

        self.m_admin = CompanyMembership.objects.create(
            company=self.company,
            user=self.admin,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=self.m_admin,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )
        self.m_branch = CompanyMembership.objects.create(
            company=self.company,
            user=self.branch_user,
            visibility_scope=CompanyMembership.VisibilityScope.SELECTED_UNITS,
            active=True,
        )
        self.m_owner_a = CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_a,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        self.m_owner_b = CompanyMembership.objects.create(
            company=self.company,
            user=self.owner_b,
            visibility_scope=CompanyMembership.VisibilityScope.OWN_RECORDS,
            active=True,
        )
        self.m_outsider = CompanyMembership.objects.create(
            company=self.other_company,
            user=self.outsider,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
            active=True,
        )
        MembershipRole.objects.create(
            membership=self.m_outsider,
            role=MembershipRole.Role.ADMINISTRATOR,
            active=True,
        )
        UnitAccess.objects.create(
            membership=self.m_branch,
            unit=self.unit_a,
            can_view=True,
            active=True,
        )
        UnitAccess.objects.create(
            membership=self.m_owner_a,
            unit=self.unit_a,
            can_view=True,
            active=True,
        )
        UnitAccess.objects.create(
            membership=self.m_owner_b,
            unit=self.unit_a,
            can_view=True,
            active=True,
        )

        self.participant_a = Participant.objects.create(
            company=self.company,
            created_by=self.admin,
            responsible_user=self.owner_a,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Fazendeiro Alfa",
            document="52998224725",
            active=True,
        )
        self.participant_a.units.add(self.unit_a)

        self.participant_b = Participant.objects.create(
            company=self.company,
            created_by=self.admin,
            responsible_user=self.owner_b,
            person_type=Participant.PersonType.INDIVIDUAL,
            name="Fazendeiro Beta",
            document="11144477735",
            active=True,
        )
        self.participant_b.units.add(self.unit_b)

        # Farms in Unit A (owner_a), Unit B (owner_b), Other Company, Standalone (company=None), and Personal
        self.farm_a = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_a,
            participant=self.participant_a,
            responsible_user=self.owner_a,
            created_by=self.owner_a,
            name="Fazenda Alfa",
            producer_name="Fazendeiro Alfa",
            car_code="MT-5107925-ALFA",
            car_status="AT",
            municipality="Sorriso",
            state_uf="MT",
        )
        self.farm_b = FarmProperty.objects.create(
            company=self.company,
            unit=self.unit_b,
            participant=self.participant_b,
            responsible_user=self.owner_b,
            created_by=self.owner_b,
            name="Fazenda Beta",
            producer_name="Fazendeiro Beta",
            municipality="Sinop",
            state_uf="MT",
        )
        self.other_farm = FarmProperty.objects.create(
            company=self.other_company,
            created_by=self.outsider,
            responsible_user=self.outsider,
            name="Fazenda Concorrente",
            state_uf="GO",
        )
        self.standalone_farm = FarmProperty.objects.create(
            company=None,
            created_by=self.admin,
            responsible_user=None,
            name="Fazenda Avulsa Standalone",
            state_uf="PR",
        )
        self.personal_farm = FarmProperty.objects.create(
            company=self.personal_company,
            created_by=self.personal_user,
            responsible_user=self.personal_user,
            name="Sítio Pessoal",
            producer_name="Produtor Individual",
            state_uf="MS",
        )

        # 3 plots on farm_a so intra-farm peer benchmarking triggers (>= 3 peers)
        self.plot_a1 = FieldPlot.objects.create(
            farm_property=self.farm_a,
            created_by=self.owner_a,
            name="Talhão A1",
            geom=_square_multipolygon(0.00),
            area_ha=Decimal("100.00"),
            is_monitoring_active=True,
        )
        self.plot_a2 = FieldPlot.objects.create(
            farm_property=self.farm_a,
            created_by=self.owner_a,
            name="Talhão A2",
            geom=_square_multipolygon(0.01),
            area_ha=Decimal("100.00"),
            is_monitoring_active=True,
        )
        self.plot_a3 = FieldPlot.objects.create(
            farm_property=self.farm_a,
            created_by=self.owner_a,
            name="Talhão A3",
            geom=_square_multipolygon(0.02),
            area_ha=Decimal("150.00"),
            is_monitoring_active=True,
        )
        self.plot_b1 = FieldPlot.objects.create(
            farm_property=self.farm_b,
            created_by=self.owner_b,
            name="Talhão B1",
            geom=_square_multipolygon(0.03),
            area_ha=Decimal("80.00"),
        )
        self.other_plot = FieldPlot.objects.create(
            farm_property=self.other_farm,
            created_by=self.outsider,
            name="Talhão Concorrente",
            geom=_square_multipolygon(0.04),
            area_ha=Decimal("90.00"),
        )
        self.standalone_plot = FieldPlot.objects.create(
            farm_property=self.standalone_farm,
            created_by=self.admin,
            name="Talhão Avulso",
            geom=_square_multipolygon(0.05),
            area_ha=Decimal("50.00"),
        )
        self.personal_plot = FieldPlot.objects.create(
            farm_property=self.personal_farm,
            created_by=self.personal_user,
            name="Talhão Pessoal",
            geom=_square_multipolygon(0.06),
            area_ha=Decimal("60.00"),
        )

        # Populate observations aligned around today so lookback windows capture everything reliably
        self.today = timezone.localdate()
        # plot_a1: healthy peer except latest cloud gap (20d) + same-orbit SAR abrupt drop + negative NDMI skew + NDRE drop
        self._seed_monitoring_pair(
            self.plot_a1,
            days_ago=34,
            ndvi="0.80",
            ndre="0.54",
            evi="0.70",
            ndmi="0.22",
            bsi="-0.22",
            nbr="0.55",
        )
        self._seed_monitoring_pair(
            self.plot_a1,
            days_ago=20,
            ndvi="0.78",
            ndre="0.44",
            evi="0.67",
            ndmi="0.11",
            bsi="-0.16",
            nbr="0.50",
            ndmi_p10="-0.10",
            ndmi_p50="0.13",
            ndmi_p90="0.15",
        )
        self._seed_monitoring_pair(
            self.plot_a2,
            days_ago=20,
            ndvi="0.79",
            ndre="0.52",
            evi="0.68",
            ndmi="0.23",
            bsi="-0.20",
            nbr="0.56",
        )
        # plot_a3 is an extreme negative NDVI peer outlier
        self._seed_monitoring_pair(
            self.plot_a3,
            days_ago=20,
            ndvi="0.48",
            ndre="0.30",
            evi="0.40",
            ndmi="0.19",
            bsi="-0.02",
            nbr="0.40",
        )

        # SAR: ascending track shows abrupt structural drop; descending outlier must be ignored
        PlotSarObservation.objects.create(
            field_plot=self.plot_a1,
            observed_at=self.today - timedelta(days=18),
            orbit_pass=PlotSarObservation.OrbitPass.ASCENDING,
            relative_orbit_number=12,
            dp_rvi=Decimal("0.6200"),
            vh_db=Decimal("-12.4000"),
            vv_db=Decimal("-7.8000"),
            vh_vv_diff_db=Decimal("-4.6000"),
        )
        PlotSarObservation.objects.create(
            field_plot=self.plot_a1,
            observed_at=self.today - timedelta(days=2),
            orbit_pass=PlotSarObservation.OrbitPass.ASCENDING,
            relative_orbit_number=12,
            dp_rvi=Decimal("0.4200"),
            vh_db=Decimal("-16.1000"),
            vv_db=Decimal("-9.2000"),
            vh_vv_diff_db=Decimal("-6.9000"),
        )
        PlotSarObservation.objects.create(
            field_plot=self.plot_a1,
            observed_at=self.today - timedelta(days=1),
            orbit_pass=PlotSarObservation.OrbitPass.DESCENDING,
            relative_orbit_number=99,
            dp_rvi=Decimal("0.7500"),
            vh_db=Decimal("-11.0000"),
            vv_db=Decimal("-7.0000"),
            vh_vv_diff_db=Decimal("-4.0000"),
        )

        # PlotInsights for fast summary/list filtering
        PlotInsight.objects.create(
            field_plot=self.plot_a1,
            coverage_stage=PlotInsight.CoverageStage.DENSE_CANOPY,
            latest_observed_at=self.today - timedelta(days=20),
            days_since_optical=20,
            latest_ndvi=Decimal("0.7800"),
            latest_ndmi=Decimal("0.1100"),
            compliance_status=ComplianceCheck.Status.BLOCKED,
            eudr_alert=True,
            alert_level=PlotInsight.AlertLevel.CRITICAL,
            alert_reasons=[{"code": "ibama", "level": "critical", "message": "Embargo IBAMA"}],
            computed_at=datetime.now(UTC),
        )
        PlotInsight.objects.create(
            field_plot=self.plot_a3,
            coverage_stage=PlotInsight.CoverageStage.VEGETATIVE,
            latest_observed_at=self.today - timedelta(days=20),
            latest_ndvi=Decimal("0.4800"),
            compliance_status=ComplianceCheck.Status.CLEAN,
            alert_level=PlotInsight.AlertLevel.WARNING,
            alert_reasons=[{"code": "lag", "level": "warning", "message": "Vigor abaixo dos pares"}],
            computed_at=datetime.now(UTC),
        )

        # Compliance history + MapBiomas trajectory on plot_a1
        ComplianceCheck.objects.create(
            field_plot=self.plot_a1,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=self.plot_a1.geom,
            checked_area_ha=Decimal("100.0000"),
            status=ComplianceCheck.Status.CLEAN,
            details_json={"reasons": ["Sem sobreposições"], "hits": []},
        )
        ComplianceCheck.objects.create(
            field_plot=self.plot_a1,
            origin=ComplianceCheck.Origin.MANUAL,
            checked_geom=self.plot_a1.geom,
            checked_area_ha=Decimal("100.0000"),
            status=ComplianceCheck.Status.BLOCKED,
            ibama_overlap_ha=Decimal("15.0000"),
            details_json={
                "reasons": ["Embargo IBAMA detectado"],
                "hits": [
                    {
                        "layer": "ibama",
                        "external_id": "EMB-2024",
                        "name": "Auto de Infração Teste",
                        "state_uf": "MT",
                        "reference_date": "2024-04-10",
                        "overlap_ha": "15.0000",
                    }
                ],
            },
        )
        PlotLandUseHistory.objects.create(
            field_plot=self.plot_a1,
            year=2020,
            total_area_ha=Decimal("100.0000"),
            native_veg_pct=Decimal("12.00"),
            agriculture_pct=Decimal("78.00"),
            pasture_pct=Decimal("10.00"),
            other_pct=Decimal("0.00"),
            native_veg_pct_2020=Decimal("12.00"),
            class_breakdown_json={"pct": {"39": 78, "15": 10, "3": 12}},
        )
        PlotLandUseHistory.objects.create(
            field_plot=self.plot_a1,
            year=2024,
            total_area_ha=Decimal("100.0000"),
            native_veg_pct=Decimal("6.00"),
            agriculture_pct=Decimal("84.00"),
            pasture_pct=Decimal("10.00"),
            other_pct=Decimal("0.00"),
            native_veg_pct_2020=Decimal("12.00"),
            post_2020_native_veg_loss_pct=Decimal("6.00"),
            eudr_conversion_alert=True,
            class_breakdown_json={"pct": {"39": 84, "15": 10, "3": 6}},
        )

    def _seed_monitoring_pair(
        self,
        plot: FieldPlot,
        *,
        days_ago: int,
        ndvi: str,
        ndre: str,
        evi: str,
        ndmi: str,
        bsi: str,
        nbr: str,
        ndmi_p10: str | None = None,
        ndmi_p50: str | None = None,
        ndmi_p90: str | None = None,
    ) -> None:
        obs_date = self.today - timedelta(days=days_ago)
        PlotOpticalObservation.objects.create(
            field_plot=plot,
            series_kind=PlotOpticalObservation.SeriesKind.MONITORING,
            observed_at=obs_date,
            window_start=obs_date - timedelta(days=6),
            window_end=obs_date,
            valid_pixel_pct=Decimal("93.00"),
            ndvi_mean=Decimal(ndvi),
            ndre_mean=Decimal(ndre),
            evi_mean=Decimal(evi),
            ndmi_mean=Decimal(ndmi),
            bsi_mean=Decimal(bsi),
            nbr_mean=Decimal(nbr),
            ndmi_p10=Decimal(ndmi_p10) if ndmi_p10 is not None else None,
            ndmi_p50=Decimal(ndmi_p50) if ndmi_p50 is not None else None,
            ndmi_p90=Decimal(ndmi_p90) if ndmi_p90 is not None else None,
        )

    def _toolkit(self, user, company) -> GeomonitoringToolkit:
        ctx = load_execution_context(user_id=user.pk, company_id=company.pk)
        return GeomonitoringToolkit(ctx)

    def test_permissive_write_operations_are_unsupported(self) -> None:
        tk = self._toolkit(self.admin, self.company)
        with self.assertRaises(AgentUnsupportedOperationError):
            tk.create()
        with self.assertRaises(AgentUnsupportedOperationError):
            tk.update(farm_id=1)
        with self.assertRaises(AgentUnsupportedOperationError):
            tk.cancel(plot_id=1)

    def test_workspace_branch_own_records_portfolio_transfer_and_standalone_non_leakage(self) -> None:
        admin_tk = self._toolkit(self.admin, self.company)
        # Admin sees farm_a + farm_b (2 farms, 4 plots) and NEVER sees standalone_farm or other_farm
        admin_farms = admin_tk.list_farms()
        self.assertEqual({f["id"] for f in admin_farms["items"]}, {self.farm_a.pk, self.farm_b.pk})
        self.assertNotIn(self.standalone_farm.pk, {f["id"] for f in admin_farms["items"]})

        with self.assertRaises(AgentNotFoundError) as exc_standalone:
            admin_tk.get_farm_analysis(self.standalone_farm.pk)
        self.assertEqual(str(exc_standalone.exception), DEFAULT_NOT_FOUND_MESSAGE)

        with self.assertRaises(AgentNotFoundError):
            admin_tk.get_plot_temporal_analysis(self.other_plot.pk)

        # SELECTED_UNITS branch_user sees ONLY unit_a
        branch_tk = self._toolkit(self.branch_user, self.company)
        self.assertEqual([f["id"] for f in branch_tk.list_farms()["items"]], [self.farm_a.pk])
        self.assertEqual(branch_tk.list_plots(farm_id=self.farm_b.pk)["items"], [])
        with self.assertRaises(AgentNotFoundError):
            branch_tk.get_plot_compliance(self.plot_b1.pk)

        # OWN_RECORDS owner_a initially sees farm_a; owner_b sees farm_b
        owner_a_tk = self._toolkit(self.owner_a, self.company)
        owner_b_tk = self._toolkit(self.owner_b, self.company)
        self.assertEqual([f["id"] for f in owner_a_tk.list_farms()["items"]], [self.farm_a.pk])
        self.assertEqual([f["id"] for f in owner_b_tk.list_farms()["items"]], [self.farm_b.pk])

        # Transfer owner_a's portfolio to owner_b -> visibility updates immediately
        transfer_user_portfolio(
            company=self.company,
            actor=self.admin,
            source_user=self.owner_a,
            target_user=self.owner_b,
        )
        refreshed_a = self._toolkit(self.owner_a, self.company)
        refreshed_b = self._toolkit(self.owner_b, self.company)
        self.assertEqual(refreshed_a.list_farms()["items"], [])
        with self.assertRaises(AgentNotFoundError):
            refreshed_a.get_farm_analysis(self.farm_a.pk)
        self.assertEqual(
            {f["id"] for f in refreshed_b.list_farms()["items"]},
            {self.farm_a.pk, self.farm_b.pk},
        )

    def test_personal_workspace_masks_corporate_fields(self) -> None:
        tk = self._toolkit(self.personal_user, self.personal_company)
        farms = tk.list_farms()
        self.assertEqual([f["id"] for f in farms["items"]], [self.personal_farm.pk])
        for corp_key in ("unit_name", "responsible_name", "participant_id", "participant_name"):
            self.assertNotIn(corp_key, farms["items"][0])

        plots = tk.list_plots()
        self.assertEqual([p["id"] for p in plots["items"]], [self.personal_plot.pk])
        for corp_key in ("unit_name", "responsible_name", "participant_id", "participant_name"):
            self.assertNotIn(corp_key, plots["items"][0])

        # Passing an ERP participant_id inside personal workspace reveals nothing
        self.assertEqual(tk.list_farms(participant_id=self.participant_a.pk)["items"], [])

        farm_digest = tk.get_farm_analysis(self.personal_farm.pk)
        self.assertNotIn("unit_name", farm_digest["farm"])

        comp_dossier = tk.get_plot_compliance(self.personal_plot.pk)
        self.assertNotIn("unit_name", comp_dossier["plot"])

    def test_temporal_season_compliance_and_farm_analysis_return_token_efficient_payloads(self) -> None:
        tk = self._toolkit(self.owner_a, self.company)

        # 1. Workspace summary
        overview = tk.summary()
        self.assertEqual(overview["counts"]["farms"], 1)
        self.assertEqual(overview["counts"]["plots"], 3)
        self.assertEqual(overview["counts"]["total_area_ha"], 350.0)
        self.assertEqual(overview["counts"]["eudr_alert_plots"], 1)
        self.assertEqual(overview["compliance_breakdown"]["blocked"]["area_ha"], 100.0)

        # 2. Farm analysis (peer benchmarks + zero GeoJSON)
        farm_analysis = tk.get_farm_analysis(self.farm_a.pk)
        ndvi_bench = next(b for b in farm_analysis["peer_benchmarks"] if b["index"] == "ndvi")
        self.assertEqual([o["plot_id"] for o in ndvi_bench["low_outliers"]], [self.plot_a3.pk])
        self.assertNotIn("MultiPolygon", json.dumps(farm_analysis))

        # 3. Temporal analysis (cloud gap + SAR same-orbit drop + skewness + cross-signals + <= 10 anchors)
        temporal = tk.get_plot_temporal_analysis(self.plot_a1.pk, lookback_days=180)
        self.assertTrue(temporal["data_quality"]["is_cloud_blind"])
        self.assertEqual(temporal["sar_cloud_gap_signal"]["orbit_pass"], "ASCENDING")
        self.assertEqual(temporal["sar_cloud_gap_signal"]["relative_orbit_number"], 12)
        self.assertEqual(temporal["sar_cloud_gap_signal"]["signal_code"], "abrupt_structural_drop")
        cross_codes = {sig["code"] for sig in temporal["cross_signals"]}
        self.assertIn("saturation_ndre_divergence", cross_codes)
        self.assertIn("localized_water_stress_p10", cross_codes)
        self.assertLessEqual(len(temporal["timeline_anchors"]), 10)
        self.assertNotIn("coordinates", json.dumps(temporal))

        # 4. Compliance & MapBiomas EUDR dossier
        dossier = tk.get_plot_compliance(self.plot_a1.pk)
        self.assertEqual(dossier["compliance"]["latest_status"], "blocked")
        self.assertEqual(dossier["compliance"]["overlaps"]["ibama"]["overlap_ha"], 15.0)
        self.assertEqual(dossier["compliance"]["overlaps"]["ibama"]["overlap_pct"], 15.0)
        self.assertEqual(dossier["land_use_eudr"]["trajectory_code"], "native_veg_loss_post_2020")
        self.assertTrue(dossier["land_use_eudr"]["eudr_conversion_alert"])

        # 5. Multi-season DB cache (must not invoke remote sync)
        PlotOpticalObservation.objects.create(
            field_plot=self.plot_a1,
            series_kind=PlotOpticalObservation.SeriesKind.SEASON_HISTORY,
            observed_at=self.today.replace(month=11, day=15) - timedelta(days=365),
            window_start=self.today.replace(month=11, day=1) - timedelta(days=365),
            window_end=self.today.replace(month=11, day=15) - timedelta(days=365),
            valid_pixel_pct=Decimal("91.00"),
            ndvi_mean=Decimal("0.64"),
            evi_mean=Decimal("0.52"),
            ndre_mean=Decimal("0.38"),
            ndmi_mean=Decimal("0.15"),
            bsi_mean=Decimal("-0.12"),
        )
        with patch("geomonitoring.services.season_history.compare_previous_seasons") as sync_mock:
            season_cmp = tk.compare_plot_seasons(self.plot_a1.pk, seasons_back=3)
        sync_mock.assert_not_called()
        self.assertEqual(len(season_cmp["seasons"]), 3)
        self.assertIn(
            season_cmp["day_of_season_benchmark"]["status_label"],
            ("ahead", "on_track", "delayed", "insufficient_history"),
        )

    def test_validation_guards_and_limit_clamping(self) -> None:
        tk = self._toolkit(self.admin, self.company)
        with self.assertRaises(AgentValidationError):
            tk.get_farm_analysis(0)
        with self.assertRaises(AgentValidationError):
            tk.get_plot_temporal_analysis(True)  # type: ignore[arg-type]
        with self.assertRaises(AgentValidationError):
            tk.get_plot_temporal_analysis(self.plot_a1.pk, lookback_days=7)
        with self.assertRaises(AgentValidationError):
            tk.compare_plot_seasons(self.plot_a1.pk, seasons_back=99)
        with self.assertRaises(AgentValidationError):
            tk.list_plots(compliance_status="invalid")
        with self.assertRaises(AgentValidationError):
            tk.list_plots(eudr_only="yes")  # type: ignore[arg-type]

        limited = tk.list_plots(limit=100)
        self.assertEqual(limited["returned"], 4)
        clamped = tk.list_plots(limit=2)
        self.assertEqual(clamped["returned"], 2)
        self.assertEqual(clamped["total_matching"], 4)
        self.assertTrue(clamped["truncated"])
