"""Read-only operational dashboard toolkit for AI agents."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ObjectDoesNotExist

from agents.toolkits.base import BaseDomainToolkit
from dashboard.services import build_operational_summary
from dashboard.services.types import OperationalSummary


def _serialize_recent_receipt(receipt: Any) -> dict[str, Any]:
    """Serialize one recent grain receipt into a compact, AI-friendly payload."""

    try:
        ticket = receipt.weighing_ticket
    except ObjectDoesNotExist:
        ticket = None

    return {
        "id": receipt.pk,
        "participant_name": receipt.participant.name,
        "unit_name": receipt.unit.name,
        "crop_year": receipt.crop_year,
        "status": receipt.status,
        "status_label": getattr(
            receipt, "dashboard_status_label", receipt.get_status_display()
        ),
        "net_weight_kg": int(ticket.net_weight_kg) if ticket is not None else None,
        "created_at": receipt.created_at.date().isoformat(),
    }


def _build_alerts(summary: OperationalSummary) -> list[dict[str, Any]]:
    """Build non-zero operational alert entries from scoped summary counts."""

    alert_specs: list[tuple[str, str, int, str]] = [
        (
            "overdue_orders",
            "Pedidos em barter vencidos",
            summary.barter_counts["overdue_orders"],
            "high",
        ),
        (
            "overdue_cprs",
            "CPRs vencidas / em execução",
            summary.barter_counts["overdue_cprs"],
            "high",
        ),
    ]
    if summary.can_browse_receipts or summary.is_company_administrator:
        alert_specs.extend(
            [
                (
                    "receipts_needs_review",
                    "Recebimentos para conferência",
                    summary.receipt_counts["needs_review"],
                    "high",
                ),
                (
                    "receipts_pending",
                    "Recebimentos aguardando confirmação",
                    summary.receipt_counts["pending"],
                    "medium",
                ),
            ]
        )

    return [
        {"code": code, "label": label, "count": count, "severity": severity}
        for code, label, count, severity in alert_specs
        if count > 0
    ]


class DashboardToolkit(BaseDomainToolkit):
    """Permissive toolkit exposing only ``summary()`` for workspace overview."""

    def summary(self) -> dict[str, Any]:
        """Return token-efficient, permission-scoped workspace KPIs and alerts.

        Why it strips UI fields:
            ``build_operational_summary`` computes the exact same counts used by
            the web home screen, while omitting HTML URLs, FontAwesome icons,
            and quick links so the model receives pure operational state.
        """

        self.ctx.validate_active()
        operational = build_operational_summary(self.ctx.company, self.ctx.membership)

        receipts_payload: dict[str, Any] | None = None
        if operational.can_browse_receipts or operational.is_company_administrator:
            receipts_payload = {
                "confirmed": operational.receipt_counts["confirmed"],
                "pending": operational.receipt_counts["pending"],
                "needs_review": operational.receipt_counts["needs_review"],
                "recent": [
                    _serialize_recent_receipt(receipt)
                    for receipt in operational.recent_receipts
                ],
            }

        return {
            "workspace": {
                "name": self.ctx.company.trade_name or self.ctx.company.legal_name,
                "workspace_type": self.ctx.company.workspace_type,
                "visibility_scope": self.ctx.visibility_scope,
                "is_admin": self.ctx.is_admin,
            },
            "counts": {
                "producers": operational.producers_count,
                "active_orders": operational.barter_counts["active_orders"],
                "overdue_orders": operational.barter_counts["overdue_orders"],
                "open_cprs": operational.barter_counts["open_cprs"],
                "overdue_cprs": operational.barter_counts["overdue_cprs"],
                "active_contracts": operational.barter_counts["active_contracts"],
            },
            "alerts": _build_alerts(operational),
            "receipts": receipts_payload,
            "capabilities": {
                "can_browse_receipts": operational.can_browse_receipts,
                "can_receive_grains": operational.can_receive,
                "can_manage_team": operational.can_manage_team,
            },
        }
