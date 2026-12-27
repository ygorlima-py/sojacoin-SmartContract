"""Celery tasks for periodic barter domain maintenance."""

from __future__ import annotations

from datetime import date
import logging

from celery import shared_task

from barter.services.operations import recalculate_overdue_statuses
from companies.models import Company

logger = logging.getLogger(__name__)


@shared_task(
    name="barter.tasks.recalculate_all_companies_overdue_statuses_task",
    ignore_result=True,
)
def recalculate_all_companies_overdue_statuses_task(
    as_of_iso: str | None = None,
) -> dict[str, int]:
    """Recalculate overdue BarterOrders and CPRs across all active companies."""

    ref_date = date.fromisoformat(as_of_iso) if as_of_iso else None
    company_ids = list(
        Company.objects.filter(active=True)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    orders_defaulted = 0
    cprs_overdue = 0
    for company_id in company_ids:
        counts = recalculate_overdue_statuses(
            company_id=company_id,
            as_of=ref_date,
        )
        orders_defaulted += counts["orders_defaulted"]
        cprs_overdue += counts["cprs_overdue"]

    summary = {
        "companies_processed": len(company_ids),
        "orders_defaulted": orders_defaulted,
        "cprs_overdue": cprs_overdue,
    }
    logger.info("Daily barter overdue recalculation completed: %s", summary)
    return summary
