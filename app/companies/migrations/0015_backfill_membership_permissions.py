from django.db import migrations


def backfill_membership_permissions(apps, schema_editor):
    CompanyMembership = apps.get_model("companies", "CompanyMembership")
    MembershipRole = apps.get_model("companies", "MembershipRole")
    CompanyInvitation = apps.get_model("companies", "CompanyInvitation")
    CompanyInvitationRole = apps.get_model("companies", "CompanyInvitationRole")

    for membership in CompanyMembership.objects.all().iterator():
        roles = set(
            MembershipRole.objects.filter(
                membership_id=membership.pk,
                active=True,
            ).values_list("role", flat=True)
        )
        updated_fields = []
        if "administrator" in roles:
            membership.visibility_scope = "all_units"
            membership.can_manage_producers = True
            membership.can_manage_orders = True
            membership.can_manage_cprs = True
            membership.can_manage_contracts = True
            membership.can_receive_grains = True
            updated_fields = [
                "visibility_scope",
                "can_manage_producers",
                "can_manage_orders",
                "can_manage_cprs",
                "can_manage_contracts",
                "can_receive_grains",
            ]
        elif "registration" in roles:
            membership.visibility_scope = "all_units"
            membership.can_manage_producers = True
            membership.can_manage_orders = True
            membership.can_manage_cprs = True
            membership.can_manage_contracts = True
            updated_fields = [
                "visibility_scope",
                "can_manage_producers",
                "can_manage_orders",
                "can_manage_cprs",
                "can_manage_contracts",
            ]
        if "receiving" in roles and not membership.can_receive_grains:
            membership.can_receive_grains = True
            updated_fields.append("can_receive_grains")

        if updated_fields:
            membership.save(update_fields=updated_fields)

    for invitation in CompanyInvitation.objects.all().iterator():
        roles = set(
            CompanyInvitationRole.objects.filter(
                invitation_id=invitation.pk,
            ).values_list("role", flat=True)
        )
        updated_fields = []
        if "administrator" in roles:
            invitation.visibility_scope = "all_units"
            invitation.is_admin = True
            invitation.can_manage_producers = True
            invitation.can_manage_orders = True
            invitation.can_manage_cprs = True
            invitation.can_manage_contracts = True
            invitation.can_receive_grains = True
            updated_fields = [
                "visibility_scope",
                "is_admin",
                "can_manage_producers",
                "can_manage_orders",
                "can_manage_cprs",
                "can_manage_contracts",
                "can_receive_grains",
            ]
        elif "registration" in roles:
            invitation.visibility_scope = "all_units"
            invitation.can_manage_producers = True
            invitation.can_manage_orders = True
            invitation.can_manage_cprs = True
            invitation.can_manage_contracts = True
            updated_fields = [
                "visibility_scope",
                "can_manage_producers",
                "can_manage_orders",
                "can_manage_cprs",
                "can_manage_contracts",
            ]
        if "receiving" in roles and not invitation.can_receive_grains:
            invitation.can_receive_grains = True
            updated_fields.append("can_receive_grains")

        if updated_fields:
            invitation.save(update_fields=updated_fields)


class Migration(migrations.Migration):

    dependencies = [
        (
            "companies",
            "0014_remove_companyinvitationunitaccess_invite_unit_access_has_perm_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(
            backfill_membership_permissions,
            migrations.RunPython.noop,
        ),
    ]
