from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point, Polygon
from django.core.exceptions import ValidationError
from django.test import TestCase

from companies.models import Company
from geomonitoring.models import FarmProperty, FieldPlot
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant


User = get_user_model()


class FarmPropertyModelTests(TestCase):
    """Tests for FarmProperty (standalone with producer_name/IE/coordinate and ERP with company/participant)."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="fazendeiro", password="secret")
        cls.company_a = Company.objects.create(legal_name="Armazém A LTDA", cnpj="12345678000190")
        cls.company_b = Company.objects.create(legal_name="Armazém B LTDA", cnpj="98765432000110")
        cls.participant_a = Participant.objects.create(
            company=cls.company_a,
            name="Produtor A",
            wallet_address="0x1111111111111111111111111111111111111111",
            wallet_address_normalized="0x1111111111111111111111111111111111111111",
            created_by=cls.user,
        )
        cls.plot_geom = normalize_to_multipolygon(
            Polygon(
                (
                    (-55.5000, -11.8600),
                    (-55.4908, -11.8600),
                    (-55.4908, -11.8690),
                    (-55.5000, -11.8690),
                    (-55.5000, -11.8600),
                ),
                srid=4326,
            )
        )

    def test_create_standalone_farm_property_with_producer_name_ie_car_and_coordinate(self):
        farm = FarmProperty.objects.create(
            created_by=self.user,
            producer_name=" João da Silva ",
            name="Fazenda Santa Maria",
            state_registration=" 13.456.789-0 ",
            car_code="mt-5107909-abc123",
            car_status=FarmProperty.CarStatus.ACTIVE,
            municipality="Sinop",
            state_uf="mt",
            location=Point(-55.5050, -11.8650, srid=4326),
        )
        farm.refresh_from_db()
        self.assertIsNone(farm.company)
        self.assertIsNone(farm.participant)
        self.assertEqual(farm.producer_name, "João da Silva")
        self.assertEqual(farm.state_registration, "13.456.789-0")
        self.assertEqual(farm.car_code, "MT-5107909-ABC123")
        self.assertEqual(farm.state_uf, "MT")
        self.assertAlmostEqual(farm.location.x, -55.5050, places=4)
        self.assertAlmostEqual(farm.location.y, -11.8650, places=4)
        self.assertEqual(str(farm), "Fazenda Santa Maria (MT)")

        plot = FieldPlot(
            created_by=self.user,
            farm_property=farm,
            name="Talhão Sede",
            geom=self.plot_geom,
        )
        plot.full_clean()
        plot.save()
        self.assertEqual(farm.field_plots.count(), 1)

    def test_erp_farm_with_matching_company_and_participant_and_plot(self):
        farm = FarmProperty(
            created_by=self.user,
            company=self.company_a,
            participant=self.participant_a,
            name="Fazenda Participante A",
            state_uf="MT",
        )
        farm.full_clean()
        farm.save()

        plot = FieldPlot.objects.create(
            created_by=self.user,
            farm_property=farm,
            name="Talhão Contrato 01",
            geom=self.plot_geom,
        )
        self.assertIn(farm, self.participant_a.farm_properties.all())
        self.assertIn(plot, farm.field_plots.all())

    def test_farm_participant_company_mismatch_fails_validation(self):
        farm = FarmProperty(
            created_by=self.user,
            company=self.company_b,
            participant=self.participant_a,
            name="Fazenda Inconsistente",
        )
        with self.assertRaises(ValidationError) as ctx:
            farm.full_clean()
        self.assertIn("participant", ctx.exception.message_dict)

    def test_farm_participant_without_company_fails_validation(self):
        farm = FarmProperty(
            created_by=self.user,
            company=None,
            participant=self.participant_a,
            name="Fazenda Sem Empresa",
        )
        with self.assertRaises(ValidationError) as ctx:
            farm.full_clean()
        self.assertIn("participant", ctx.exception.message_dict)
