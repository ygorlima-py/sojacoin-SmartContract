"""Typed domain contracts for the company operational dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from receipts.models import Receipt


Tone = Literal["neutral", "success", "warning", "danger"]


@dataclass(frozen=True)
class HomeMetric:
    """A compact number and destination shown in the home summary."""

    label: str
    value: int
    icon: str
    url: str | None


@dataclass(frozen=True)
class HomeTask:
    """A pending count, optionally linked to an authorized workflow page."""

    label: str
    count: int
    icon: str
    tone: Tone
    url: str | None
    help_text: str = ""


@dataclass(frozen=True)
class HomeQuickLink:
    """A navigation link the current company member can open."""

    label: str
    icon: str
    url: str


@dataclass(frozen=True)
class HomeSnapshot:
    """All company-scoped values required by the home template."""

    metrics: tuple[HomeMetric, ...]
    tasks: tuple[HomeTask, ...]
    recent_receipts: tuple[Receipt, ...]
    quick_links: tuple[HomeQuickLink, ...]
    can_browse_receipts: bool
    can_receive: bool
    can_manage_team: bool


@dataclass(frozen=True)
class OperationalSummary:
    """Raw permission-scoped company metrics shared by dashboard views and AI toolkits."""

    barter_counts: dict[str, int]
    producers_count: int
    receipt_counts: dict[str, int]
    recent_receipts: tuple[Receipt, ...]
    can_browse_receipts: bool
    can_receive: bool
    is_company_administrator: bool
    can_manage_team: bool
