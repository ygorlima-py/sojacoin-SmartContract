"""Shared ownership defaulting helpers across multi-tenant ERP models."""

from __future__ import annotations

from typing import Any, Collection


def sync_default_responsible_user(record: Any) -> None:
    """Default ``responsible_user`` from ``created_by`` when omitted on creation.

    Why:
        Separating ``responsible_user`` (transferable current portfolio owner)
        from ``created_by`` (immutable creator audit trail) lets portfolios be
        reassigned without altering audit history, while preserving seamless
        creation for existing callers, Personal Accounts, and test fixtures.
        Active company membership is enforced on creation/transfer in forms and
        services—not inside model ``save()``—so offboarded employees whose
        ``CompanyMembership.active`` becomes ``False`` do not break reads or
        unrelated updates before their portfolio is reassigned.
    """

    if (
        getattr(record, "responsible_user_id", None) is None
        and getattr(record, "created_by_id", None) is not None
    ):
        record.responsible_user_id = record.created_by_id


class ResponsibleOwnershipMixin:
    """Populate default ``responsible_user`` before ``Model.clean_fields()`` runs.

    Why:
        Django's ``full_clean()`` validates non-null FK fields inside
        ``clean_fields()`` *before* calling ``clean()``. Syncing the default
        here guarantees both ``ModelForm`` validation and direct ``full_clean()`` /
        ``save()`` calls pass without requiring callers to pass
        ``responsible_user`` explicitly.
    """

    def clean_fields(self, exclude: Collection[str] | None = None) -> None:
        sync_default_responsible_user(self)
        super().clean_fields(exclude=exclude)  # type: ignore[misc]
