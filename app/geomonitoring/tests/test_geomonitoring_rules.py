"""Tests for geomonitoring authorization and standalone vs ERP tenant scoping rules."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.gis.geos import Polygon
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import TestCase

from companies.models import Company, CompanyMembership, MembershipRole
from geomonitoring.models import ComplianceCheck, FarmProperty, FieldPlot
from geomonitoring.rules import (
    can_access_farm,
    can_access_plot,
    require_company_monitoring_access,
    require_compliance_check_access,
    require_farm_access,
    require_monitoring_user,
    require_plot_access,
    require_plot_target_farm,
    resolve_monitoring_context,
    visible_farms_for_user,
    visible_plots_for_user,
)
from geomonitoring.utils.geometry import normalize_to_multipolygon
from participants.models import Participant

User = get_user_model()


class GeomonitoringRulesTests(TestCase):
    """Verify strict separation between standalone ownership and ERP company/role access."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.owner_standalone = User.objects.create_user(username="produtor_avulso", password="secret")
        cls.other_user = User.objects.create_user(username="terceiro", password="secret")
        cls.system_granter = User.objects.create_user(username="system_granter", password="secret")
        cls.inactive_user = User.objects.create_user(
            username="inativo",
            password="secret",
            is_active=False,
        )

        cls.company_admin = User.objects.create_user(username="admin_a", password="secret")
        cls.company_registration = User.objects.create_user(username="cadastro_a", password="secret")
        cls.company_auditor = User.objects.create_user(username="auditor_a", password="secret")
        cls.company_b_admin = User.objects.create_user(username="admin_b", password="secret")

        cls.company_a = Company.objects.create(legal_name="Armazem Alpha LTDA", cnpj="11111111000191")
        cls.company_b = Company.objects.create(legal_name="Armazem Beta LTDA", cnpj="22222222000192")
        cls.inactive_company = Company.objects.create(
            legal_name="Armazem Inativo LTDA",
            cnpj="33333333000193",
            active=False,
        )

        cls.admin_membership = CompanyMembership.objects.create(company=cls.company_a, user=cls.company_admin)
        MembershipRole.objects.create(
            membership=cls.admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.system_granter,
        )

        cls.reg_membership = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.company_registration,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=cls.reg_membership,
            role=MembershipRole.Role.REGISTRATION,
            granted_by=cls.company_admin,
        )

        cls.auditor_membership = CompanyMembership.objects.create(
            company=cls.company_a,
            user=cls.company_auditor,
            visibility_scope=CompanyMembership.VisibilityScope.ALL_UNITS,
        )
        MembershipRole.objects.create(
            membership=cls.auditor_membership,
            role=MembershipRole.Role.RECEIVING,
            granted_by=cls.company_admin,
        )

        cls.b_admin_membership = CompanyMembership.objects.create(
            company=cls.company_b,
            user=cls.company_b_admin,
        )
        MembershipRole.objects.create(
            membership=cls.b_admin_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.system_granter,
        )

        cls.inactive_company_membership = CompanyMembership.objects.create(
            company=cls.inactive_company,
            user=cls.company_admin,
        )
        MembershipRole.objects.create(
            membership=cls.inactive_company_membership,
            role=MembershipRole.Role.ADMINISTRATOR,
            granted_by=cls.system_granter,
        )

        cls.participant_a = Participant.objects.create(
            company=cls.company_a,
            name="Produtor Alpha",
            wallet_address="0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            created_by=cls.company_admin,
        )
        cls.participant_b = Participant.objects.create(
            company=cls.company_b,
            name="Produtor Beta",
            wallet_address="0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            created_by=cls.company_b_admin,
        )

        cls.plot_geom = normalize_to_multipolygon(
            Polygon(
                (
                    (-55.50, -11.80),
                    (-55.49, -11.80),
                    (-55.49, -11.81),
                    (-55.50, -11.81),
                    (-55.50, -11.80),
                ),
                srid=4326,
            )
        )

        cls.standalone_farm = FarmProperty.objects.create(
            created_by=cls.owner_standalone,
            producer_name="Produtor Avulso",
            name="Fazenda Avulsa",
        )
        cls.standalone_farm_plot = FieldPlot.objects.create(
            created_by=cls.owner_standalone,
            farm_property=cls.standalone_farm,
            name="Talhao Fazenda Avulsa",
            geom=cls.plot_geom,
        )
        cls.loose_plot = FieldPlot.objects.create(
            created_by=cls.owner_standalone,
            name="Talhao Solto",
            geom=cls.plot_geom,
        )

        cls.erp_farm_a = FarmProperty.objects.create(
            created_by=cls.company_registration,
            company=cls.company_a,
            participant=cls.participant_a,
            name="Fazenda Alpha",
        )
        cls.erp_plot_a = FieldPlot.objects.create(
            created_by=cls.company_registration,
            farm_property=cls.erp_farm_a,
            name="Talhao Alpha",
            geom=cls.plot_geom,
        )

        cls.erp_farm_b = FarmProperty.objects.create(
            created_by=cls.company_b_admin,
            company=cls.company_b,
            participant=cls.participant_b,
            name="Fazenda Beta",
        )
        cls.erp_plot_b = FieldPlot.objects.create(
            created_by=cls.company_b_admin,
            farm_property=cls.erp_farm_b,
            name="Talhao Beta",
            geom=cls.plot_geom,
        )

    def test_rejects_anonymous_and_inactive_users(self) -> None:
        with self.assertRaises(PermissionDenied):
            require_monitoring_user(AnonymousUser())

        with self.assertRaises(PermissionDenied):
            require_monitoring_user(self.inactive_user)

        self.assertEqual(visible_farms_for_user(AnonymousUser()).count(), 0)
        self.assertEqual(visible_plots_for_user(self.inactive_user).count(), 0)

    def test_standalone_context_and_strict_creator_ownership(self) -> None:
        ctx = resolve_monitoring_context(self.owner_standalone)
        self.assertFalse(ctx.is_erp_mode)
        self.assertTrue(ctx.can_manage)

        # Standalone mode cannot attach a blockchain Participant
        with self.assertRaises(PermissionDenied):
            resolve_monitoring_context(self.owner_standalone, participant=self.participant_a)

        self.assertTrue(can_access_farm(self.owner_standalone, self.standalone_farm, manage=True))
        self.assertTrue(can_access_plot(self.owner_standalone, self.loose_plot, manage=True))

        # Unrelated user cannot view or manage standalone farm or loose plot
        self.assertFalse(can_access_farm(self.other_user, self.standalone_farm, manage=False))
        self.assertFalse(can_access_plot(self.other_user, self.loose_plot, manage=False))
        with self.assertRaises(PermissionDenied):
            require_farm_access(self.other_user, self.standalone_farm, manage=False)
        with self.assertRaises(PermissionDenied):
            require_plot_access(self.other_user, self.loose_plot, manage=True)

    def test_erp_roles_separate_manage_and_read_permissions(self) -> None:
        admin_ctx = require_company_monitoring_access(
            self.company_admin,
            self.company_a.pk,
            manage=True,
            participant=self.participant_a,
        )
        self.assertTrue(admin_ctx.is_erp_mode)
        self.assertTrue(admin_ctx.can_manage)

        reg_ctx = require_farm_access(self.company_registration, self.erp_farm_a, manage=True)
        self.assertTrue(reg_ctx.can_manage)

        # Geomonitoring is free for all active company members within their visibility scope
        member_ctx = require_farm_access(self.company_auditor, self.erp_farm_a, manage=True)
        self.assertTrue(member_ctx.can_manage)
        self.assertTrue(can_access_plot(self.company_auditor, self.erp_plot_a, manage=True))

        # Creator-only member cannot view or manage another user's farm/plot
        self.auditor_membership.visibility_scope = CompanyMembership.VisibilityScope.OWN_RECORDS
        self.auditor_membership.save(update_fields=["visibility_scope"])
        self.assertFalse(can_access_plot(self.company_auditor, self.erp_plot_a, manage=False))
        with self.assertRaises(PermissionDenied):
            require_plot_access(self.company_auditor, self.erp_plot_a, manage=True)
        self.auditor_membership.visibility_scope = CompanyMembership.VisibilityScope.ALL_UNITS
        self.auditor_membership.save(update_fields=["visibility_scope"])

    def test_revoked_role_inactive_membership_and_non_member_isolation(self) -> None:
        # Non-member receives 404 to hide tenant existence
        with self.assertRaises(Http404):
            require_company_monitoring_access(self.company_b_admin, self.company_a.pk)
        self.assertFalse(can_access_farm(self.company_b_admin, self.erp_farm_a))

        # Even without legacy roles, an active company member keeps geomonitoring access
        role = self.reg_membership.roles.get(role=MembershipRole.Role.REGISTRATION)
        role.active = False
        role.save(update_fields=["active"])
        self.assertTrue(can_access_farm(self.company_registration, self.erp_farm_a, manage=True))

        # Deactivated membership loses even read access (404)
        self.auditor_membership.active = False
        self.auditor_membership.save(update_fields=["active"])
        with self.assertRaises(Http404):
            require_plot_access(self.company_auditor, self.erp_plot_a, manage=False)

    def test_inactive_company_allows_read_but_blocks_manage(self) -> None:
        inactive_farm = FarmProperty.objects.create(
            created_by=self.company_admin,
            company=self.inactive_company,
            name="Fazenda Empresa Inativa",
        )
        read_ctx = require_farm_access(self.company_admin, inactive_farm, manage=False)
        self.assertFalse(read_ctx.can_manage)

        with self.assertRaises(PermissionDenied):
            require_farm_access(self.company_admin, inactive_farm, manage=True)

    def test_cross_company_participant_and_target_farm_guards(self) -> None:
        with self.assertRaises(PermissionDenied):
            require_company_monitoring_access(
                self.company_admin,
                self.company_a.pk,
                manage=True,
                participant=self.participant_b,
            )

        # ERP mode cannot create loose plots without a FarmProperty
        with self.assertRaises(PermissionDenied):
            require_plot_target_farm(
                self.company_admin,
                farm_property=None,
                company_id=self.company_a.pk,
            )

        # ERP workspace A cannot attach plots to a standalone farm or company B farm
        with self.assertRaises(PermissionDenied):
            require_plot_target_farm(
                self.company_admin,
                farm_property=self.standalone_farm,
                company_id=self.company_a.pk,
            )
        with self.assertRaises(PermissionDenied):
            require_plot_target_farm(
                self.company_admin,
                farm_property=self.erp_farm_b,
                company_id=self.company_a.pk,
            )

        valid_ctx = require_plot_target_farm(
            self.company_admin,
            farm_property=self.erp_farm_a,
            company_id=self.company_a.pk,
        )
        self.assertEqual(valid_ctx.company, self.company_a)

    def test_visible_querysets_strictly_isolate_standalone_and_company_scopes(self) -> None:
        standalone_farms = list(visible_farms_for_user(self.owner_standalone, company=None))
        self.assertEqual(standalone_farms, [self.standalone_farm])

        standalone_plots = set(visible_plots_for_user(self.owner_standalone, company=None))
        self.assertEqual(standalone_plots, {self.standalone_farm_plot, self.loose_plot})

        company_a_farms = list(visible_farms_for_user(self.company_auditor, company=self.company_a))
        self.assertEqual(company_a_farms, [self.erp_farm_a])

        company_a_plots = list(visible_plots_for_user(self.company_auditor, company=self.company_a))
        self.assertEqual(company_a_plots, [self.erp_plot_a])

        # Non-member querying company_a gets empty queryset cleanly
        self.assertEqual(visible_farms_for_user(self.company_b_admin, company=self.company_a).count(), 0)
        self.assertEqual(visible_plots_for_user(self.company_b_admin, company=self.company_a).count(), 0)

    def test_compliance_check_access_rules(self) -> None:
        plot_check = ComplianceCheck.objects.create(
            field_plot=self.erp_plot_a,
            checked_by=self.company_registration,
            origin=ComplianceCheck.Origin.PLOT_SAVE,
            checked_geom=self.plot_geom,
            checked_area_ha=Decimal("120.0000"),
        )
        public_anon_check = ComplianceCheck.objects.create(
            origin=ComplianceCheck.Origin.LANDING_PUBLIC,
            checked_geom=self.plot_geom,
            checked_area_ha=Decimal("120.0000"),
        )
        personal_check = ComplianceCheck.objects.create(
            checked_by=self.owner_standalone,
            origin=ComplianceCheck.Origin.MANUAL,
            checked_geom=self.plot_geom,
            checked_area_ha=Decimal("120.0000"),
        )

        # Company auditor can view check linked to company A's plot; outsider cannot
        require_compliance_check_access(self.company_auditor, plot_check)
        with self.assertRaises(Http404):
            require_compliance_check_access(self.company_b_admin, plot_check)

        # Personal unlinked check is readable only by its creator
        require_compliance_check_access(self.owner_standalone, personal_check)
        with self.assertRaises(PermissionDenied):
            require_compliance_check_access(self.other_user, personal_check)

        # Anonymous landing check is not exposed as a personal saved check
        with self.assertRaises(PermissionDenied):
            require_compliance_check_access(self.owner_standalone, public_anon_check)
