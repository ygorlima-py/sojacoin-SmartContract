"""Institutional PDF dossier (ReportLab) and ZIP bundler for EUDR / TRACES exports.

Pure-Python PDF rendering with zero native OS dependencies (no cairo/pango),
shared cleanly between ``FarmProperty`` and ``TradingContract`` export views.

Design discipline: monochrome neutral hierarchy (white surface, graphite ink,
hairline borders), with green and red reserved strictly for pass/fail signals.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest
from django.utils.text import slugify
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    Image,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

# Restrained institutional palette: monochrome + semantic green/red only.
_INK = colors.HexColor("#17211A")
_INK_MUTED = colors.HexColor("#555E58")
_INK_SUBTLE = colors.HexColor("#7E8781")
_BORDER = colors.HexColor("#D8DDD8")
_BORDER_STRONG = colors.HexColor("#BCC3BC")
_SURFACE_TINT = colors.HexColor("#F7F8F7")
_GREEN = colors.HexColor("#1E6B3C")
_RED = colors.HexColor("#9C352A")

_LOGO_PATH = Path(settings.BASE_DIR) / "static" / "images" / "sojacoin-logo.png"

_STATUS_META = {
    "clean": ("Conforme", _GREEN),
    "warning": ("Atenção", _INK_MUTED),
    "blocked": ("Bloqueado", _RED),
    "unchecked": ("Não verificado", _INK_SUBTLE),
}


class _NumberedFooterCanvas(canvas.Canvas):
    """Canvas adding a minimal hairline footer with ``Página X de Y`` on every page."""

    def __init__(self, *args: Any, footer_left: str = "", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._saved_page_states: list[dict[str, Any]] = []
        self._footer_left = footer_left

    def showPage(self) -> None:
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        total_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(total_pages)
            super().showPage()
        super().save()

    def _draw_footer(self, total_pages: int) -> None:
        width, _height = A4
        left_x = 16 * mm
        right_x = width - 16 * mm
        y = 11 * mm
        self.saveState()
        self.setStrokeColor(_BORDER)
        self.setLineWidth(0.5)
        self.line(left_x, y + 4 * mm, right_x, y + 4 * mm)
        self.setFont("Helvetica", 7.2)
        self.setFillColor(_INK_SUBTLE)
        self.drawString(left_x, y, self._footer_left)
        self.drawRightString(right_x, y, f"Página {self._pageNumber} de {total_pages}")
        self.restoreState()


def _fmt_pt_number(value: float | int | None, decimals: int = 2) -> str:
    if value is None:
        return "—"
    formatted = f"{float(value):,.{decimals}f}"
    return formatted.replace(",", "_").replace(".", ",").replace("_", ".")


def _fmt_iso_date(raw: str | None) -> str:
    if not raw:
        return "—"
    text = str(raw)
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        yyyy, mm_str, dd = text[:4], text[5:7], text[8:10]
        if len(text) >= 16 and text[10] in ("T", " "):
            return f"{dd}/{mm_str}/{yyyy} {text[11:16]} UTC"
        return f"{dd}/{mm_str}/{yyyy}"
    return text


def _safe_text(value: Any) -> str:
    """Escape XML entities for ReportLab Paragraph markup."""
    return (
        str(value if value is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _build_styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "ScTitle",
            parent=base["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=15,
            leading=18.5,
            textColor=_INK,
            leftIndent=0,
            spaceBefore=0,
            spaceAfter=2,
        ),
        "subtitle": ParagraphStyle(
            "ScSubtitle",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8.2,
            leading=11.5,
            textColor=_INK_MUTED,
            leftIndent=0,
            spaceBefore=0,
            spaceAfter=0,
        ),
        "ref_right": ParagraphStyle(
            "ScRefRight",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            textColor=_INK,
            alignment=TA_RIGHT,
        ),
        "meta_right": ParagraphStyle(
            "ScMetaRight",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.4,
            leading=10,
            textColor=_INK_SUBTLE,
            alignment=TA_RIGHT,
        ),
        "section": ParagraphStyle(
            "ScSection",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=9,
            leading=12,
            textColor=_INK,
            leftIndent=0,
            spaceBefore=0,
            spaceAfter=0,
        ),
        "section_meta": ParagraphStyle(
            "ScSectionMeta",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.4,
            leading=10,
            textColor=_INK_SUBTLE,
            alignment=TA_RIGHT,
        ),
        "kpi_label": ParagraphStyle(
            "ScKpiLabel",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=6.6,
            leading=8.5,
            textColor=_INK_SUBTLE,
            alignment=TA_LEFT,
        ),
        "kpi_value": ParagraphStyle(
            "ScKpiValue",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=12.5,
            leading=15.5,
            textColor=_INK,
            alignment=TA_LEFT,
        ),
        "th": ParagraphStyle(
            "ScTh",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=6.8,
            leading=9,
            textColor=_INK_MUTED,
            alignment=TA_LEFT,
        ),
        "th_right": ParagraphStyle(
            "ScThRight",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=6.8,
            leading=9,
            textColor=_INK_MUTED,
            alignment=TA_RIGHT,
        ),
        "td": ParagraphStyle(
            "ScTd",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.8,
            leading=10.5,
            textColor=_INK,
            alignment=TA_LEFT,
        ),
        "td_muted": ParagraphStyle(
            "ScTdMuted",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.4,
            leading=10,
            textColor=_INK_MUTED,
            alignment=TA_LEFT,
        ),
        "td_right": ParagraphStyle(
            "ScTdRight",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.8,
            leading=10.5,
            textColor=_INK,
            alignment=TA_RIGHT,
        ),
        "body": ParagraphStyle(
            "ScBody",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=7.7,
            leading=11.5,
            textColor=_INK,
            leftIndent=0,
        ),
        "disclaimer": ParagraphStyle(
            "ScDisclaimer",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=6.9,
            leading=9.8,
            textColor=_INK_SUBTLE,
            leftIndent=0,
        ),
    }


def _section_header(
    title: str,
    width: float,
    styles: dict[str, ParagraphStyle],
    right_meta: str = "",
) -> Table:
    """Build a section header table locked flush to the exact outer table width."""
    tbl = Table(
        [
            [
                Paragraph(_safe_text(title), styles["section"]),
                Paragraph(_safe_text(right_meta), styles["section_meta"]),
            ]
        ],
        colWidths=[width * 0.56, width * 0.44],
        hAlign="LEFT",
    )
    tbl.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ]
        )
    )
    return tbl


def _base_table_style() -> list[tuple[Any, ...]]:
    """Shared Swiss-grid table styling: crisp header rule, clean horizontal rows, zero clutter."""
    return [
        ("BACKGROUND", (0, 0), (-1, 0), _SURFACE_TINT),
        ("BOX", (0, 0), (-1, -1), 0.5, _BORDER),
        ("LINEBELOW", (0, 0), (-1, 0), 0.75, _BORDER_STRONG),
        ("LINEBELOW", (0, 1), (-1, -2), 0.4, _BORDER),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        ("TOPPADDING", (0, 1), (-1, -1), 5.5),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 5.5),
        ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
        ("VALIGN", (0, 1), (-1, -1), "TOP"),
    ]


def build_eudr_dossier_pdf(summary: dict[str, Any]) -> bytes:
    """Render an institutional A4 PDF dossier from a ``build_dds_summary`` dictionary."""
    buffer = io.BytesIO()
    content_width = A4[0] - 32 * mm
    styles = _build_styles()

    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=14 * mm,
        bottomMargin=20 * mm,
        title=f"Relatório EUDR - {summary.get('reference', 'SojaCoin')}",
        author="SojaCoin",
    )

    story: list[Any] = []
    totals = summary.get("totals") or {}
    counts = totals.get("compliance_counts") or {}
    ready = bool(summary.get("ready_for_traces_upload"))

    # --- Header ---
    logo_cell: Any = Paragraph("<b>SojaCoin</b>", styles["title"])
    if _LOGO_PATH.exists():
        img = Image(str(_LOGO_PATH), width=35 * mm, height=11.5 * mm, kind="proportional")
        img.hAlign = "LEFT"
        logo_cell = img

    ref_text = _safe_text(summary.get("reference") or "—")
    gen_text = _fmt_iso_date(summary.get("generated_at"))
    scope_label = (
        "Contrato Trading (CCV)"
        if summary.get("scope") == "trading_contract"
        else "Fazenda / Propriedade"
    )

    header_tbl = Table(
        [
            [
                logo_cell,
                [
                    Paragraph(_safe_text(scope_label), styles["meta_right"]),
                    Paragraph(ref_text, styles["ref_right"]),
                    Paragraph(f"Emitido em {gen_text}", styles["meta_right"]),
                ],
            ]
        ],
        colWidths=[content_width * 0.45, content_width * 0.55],
        hAlign="LEFT",
    )
    header_tbl.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("LINEBELOW", (0, 0), (-1, 0), 1.0, _INK),
            ]
        )
    )
    story.append(header_tbl)
    story.append(Spacer(1, 5.5 * mm))

    # Title block locked flush left via zero-padding table.
    title_tbl = Table(
        [
            [
                [
                    Paragraph("Relatório de Conformidade EUDR", styles["title"]),
                    Paragraph(
                        "Regulamento (UE) 2023/1115 · Soja (NCM/HS "
                        f"{_safe_text((summary.get('commodity') or {}).get('hs_code', '1201'))}) · "
                        "País: BR · Corte: 31/12/2020",
                        styles["subtitle"],
                    ),
                ]
            ]
        ],
        colWidths=[content_width],
        hAlign="LEFT",
    )
    title_tbl.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(title_tbl)
    story.append(Spacer(1, 4.5 * mm))

    # --- KPI Strip (monochrome + semantic green/red on readiness only) ---
    ready_label = "Sim" if ready else "Pendente"
    ready_color = _GREEN if ready else _RED
    kpi_tbl = Table(
        [
            [
                [Paragraph("FAZENDAS", styles["kpi_label"]), Paragraph(str(totals.get("farm_count", 0)), styles["kpi_value"])],
                [Paragraph("TALHÕES MAPEADOS", styles["kpi_label"]), Paragraph(str(totals.get("plot_count", 0)), styles["kpi_value"])],
                [Paragraph("ÁREA TOTAL", styles["kpi_label"]), Paragraph(f"{_fmt_pt_number(totals.get('total_area_ha', 0))} ha", styles["kpi_value"])],
                [
                    Paragraph("PRONTO P/ TRACES", styles["kpi_label"]),
                    Paragraph(f'<font color="{ready_color.hexval()}">{ready_label}</font>', styles["kpi_value"]),
                ],
            ]
        ],
        colWidths=[content_width / 4.0] * 4,
        hAlign="LEFT",
    )
    kpi_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("BOX", (0, 0), (-1, -1), 0.5, _BORDER),
                ("LINEBEFORE", (1, 0), (-1, -1), 0.5, _BORDER),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    story.append(kpi_tbl)

    # --- Optional Contract Block ---
    contract = summary.get("contract")
    if isinstance(contract, dict) and contract:
        story.append(Spacer(1, 6 * mm))
        story.append(_section_header("Dados do Contrato Comercial (CCV)", content_width, styles))
        c_rows = [
            [
                Paragraph("CONTRATO", styles["th"]),
                Paragraph("TRADING / COMPRADOR", styles["th"]),
                Paragraph("SAFRA", styles["th"]),
                Paragraph("VOLUME CONTRATADO", styles["th_right"]),
                Paragraph("VOLUME ENTREGUE", styles["th_right"]),
            ],
            [
                Paragraph(_safe_text(contract.get("contract_number") or "—"), styles["td"]),
                Paragraph(_safe_text(contract.get("trading_name") or "—"), styles["td"]),
                Paragraph(_safe_text(contract.get("crop_year") or "—"), styles["td"]),
                Paragraph(
                    f"{_fmt_pt_number(contract.get('contracted_bags'), 0)} sc "
                    f"({_fmt_pt_number(contract.get('contracted_kg'), 0)} kg)"
                    if contract.get("contracted_kg") is not None
                    else "—",
                    styles["td_right"],
                ),
                Paragraph(
                    f"{_fmt_pt_number(contract.get('delivered_bags'), 0)} sc "
                    f"({_fmt_pt_number(contract.get('delivered_kg'), 0)} kg)"
                    if contract.get("delivered_kg") is not None
                    else "—",
                    styles["td_right"],
                ),
            ],
        ]
        c_tbl = Table(
            c_rows,
            colWidths=[
                content_width * 0.16,
                content_width * 0.28,
                content_width * 0.12,
                content_width * 0.22,
                content_width * 0.22,
            ],
            hAlign="LEFT",
        )
        c_tbl.setStyle(TableStyle(_base_table_style()))
        story.append(c_tbl)

    # --- Origin Farms Table ---
    story.append(Spacer(1, 6 * mm))
    story.append(_section_header("Fazendas de Origem e Registro CAR", content_width, styles))
    farms = summary.get("farms") or []
    f_rows = [
        [
            Paragraph("FAZENDA", styles["th"]),
            Paragraph("PRODUTOR", styles["th"]),
            Paragraph("MUNICÍPIO / UF", styles["th"]),
            Paragraph("CÓDIGO CAR / SITUAÇÃO", styles["th"]),
            Paragraph("TALHÕES", styles["th_right"]),
            Paragraph("ÁREA (HA)", styles["th_right"]),
        ]
    ]
    if farms:
        for farm in farms:
            loc = " / ".join(p for p in [farm.get("municipality"), farm.get("state_uf")] if p) or "—"
            car_code = _safe_text(farm.get("car_code") or "Não informado")
            car_status = _safe_text(farm.get("car_status_display") or "—")
            f_rows.append(
                [
                    Paragraph(f"<b>{_safe_text(farm.get('name'))}</b>", styles["td"]),
                    Paragraph(_safe_text(farm.get("producer_name") or "—"), styles["td"]),
                    Paragraph(_safe_text(loc), styles["td_muted"]),
                    Paragraph(f"{car_code}<br/><font color='#7E8781'>{car_status}</font>", styles["td_muted"]),
                    Paragraph(str(farm.get("plot_count", 0)), styles["td_right"]),
                    Paragraph(_fmt_pt_number(farm.get("total_area_ha", 0)), styles["td_right"]),
                ]
            )
    else:
        f_rows.append([Paragraph("Nenhuma fazenda vinculada.", styles["td_muted"])] + [""] * 5)

    f_tbl = Table(
        f_rows,
        colWidths=[
            content_width * 0.21,
            content_width * 0.19,
            content_width * 0.14,
            content_width * 0.24,
            content_width * 0.10,
            content_width * 0.12,
        ],
        repeatRows=1,
        hAlign="LEFT",
    )
    f_tbl.setStyle(TableStyle(_base_table_style()))
    story.append(f_tbl)

    # --- Plots & Compliance Table ---
    story.append(Spacer(1, 6 * mm))
    rollup_meta = (
        f"Conforme: {counts.get('clean', 0)} · Atenção: {counts.get('warning', 0)} · "
        f"Bloqueado: {counts.get('blocked', 0)} · N/verif.: {counts.get('unchecked', 0)}"
    )
    story.append(
        _section_header(
            "Talhões, Conformidade e Pós-2020",
            content_width,
            styles,
            right_meta=rollup_meta,
        )
    )
    plots = summary.get("plots") or []
    p_rows = [
        [
            Paragraph("TALHÃO / FAZENDA", styles["th"]),
            Paragraph("ÁREA (HA)", styles["th_right"]),
            Paragraph("GEOMETRIA", styles["th"]),
            Paragraph("COMPLIANCE", styles["th"]),
            Paragraph("SOBREPOSIÇÕES (HA)", styles["th"]),
            Paragraph("PÓS-2020", styles["th"]),
        ]
    ]
    if plots:
        for plot in plots:
            status_label, status_color = _STATUS_META.get(
                plot.get("compliance_status", "unchecked"), ("Não verificado", _INK_SUBTLE)
            )
            overlaps = plot.get("overlaps_ha") or {}
            overlap_parts = []
            for label, key in [
                ("IBAMA", "ibama"),
                ("PRODES", "prodes"),
                ("TI", "indigenous_land"),
                ("UC", "conservation_unit"),
            ]:
                val = float(overlaps.get(key) or 0)
                if val > 0:
                    overlap_parts.append(f"{label}: {_fmt_pt_number(val)}")
            overlap_text = ", ".join(overlap_parts) if overlap_parts else "Nenhuma"

            if plot.get("eudr_post_2020_alert"):
                loss = plot.get("post_2020_native_veg_loss_pct")
                loss_txt = f" ({_fmt_pt_number(loss, 1)}%)" if loss is not None else ""
                eudr_text = f'<font color="{_RED.hexval()}"><b>Alerta{loss_txt}</b></font>'
            elif plot.get("land_use_year"):
                eudr_text = f'<font color="{_GREEN.hexval()}">Sem alerta</font>'
            else:
                eudr_text = '<font color="#7E8781">Não avaliado</font>'

            geom_label = _safe_text(plot.get("geometry_type") or "—")
            if not plot.get("exported"):
                geom_label = f'<font color="{_RED.hexval()}">{geom_label} (omitido)</font>'

            p_rows.append(
                [
                    Paragraph(
                        f"<b>{_safe_text(plot.get('plot_name'))}</b><br/>"
                        f"<font color='#7E8781'>{_safe_text(plot.get('farm_name'))}</font>",
                        styles["td"],
                    ),
                    Paragraph(_fmt_pt_number(plot.get("area_ha", 0)), styles["td_right"]),
                    Paragraph(geom_label, styles["td_muted"]),
                    Paragraph(
                        f'<font color="{status_color.hexval()}"><b>{status_label}</b></font>',
                        styles["td"],
                    ),
                    Paragraph(_safe_text(overlap_text), styles["td_muted"]),
                    Paragraph(eudr_text, styles["td"]),
                ]
            )
    else:
        p_rows.append([Paragraph("Nenhum talhão mapeado.", styles["td_muted"])] + [""] * 5)

    p_tbl = Table(
        p_rows,
        colWidths=[
            content_width * 0.25,
            content_width * 0.11,
            content_width * 0.12,
            content_width * 0.14,
            content_width * 0.23,
            content_width * 0.15,
        ],
        repeatRows=1,
        hAlign="LEFT",
    )
    p_tbl.setStyle(TableStyle(_base_table_style()))
    story.append(p_tbl)

    # --- Warnings / Pendências (clean monochrome box, subtle left rule only) ---
    warnings = summary.get("warnings") or []
    story.append(Spacer(1, 6 * mm))
    story.append(_section_header("Avisos e Pontos de Atenção", content_width, styles))
    if warnings:
        warn_items = "<br/>".join(f"• {_safe_text(w)}" for w in warnings[:25])
        if len(warnings) > 25:
            warn_items += f"<br/>• ... (+{len(warnings) - 25} aviso(s) adicional(is) no resumo JSON)"
        w_tbl = Table([[Paragraph(warn_items, styles["body"])]], colWidths=[content_width], hAlign="LEFT")
        w_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), _SURFACE_TINT),
                    ("BOX", (0, 0), (-1, -1), 0.5, _BORDER),
                    ("LINEBEFORE", (0, 0), (0, -1), 2.0, _RED if totals.get("eudr_post_2020_alert_count") or counts.get("blocked") else _BORDER_STRONG),
                    ("LEFTPADDING", (0, 0), (-1, -1), 9),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ]
            )
        )
        story.append(w_tbl)
    else:
        ok_tbl = Table(
            [[Paragraph("Nenhuma pendência ou alerta identificado nos registros verificados.", styles["body"])]],
            colWidths=[content_width],
            hAlign="LEFT",
        )
        ok_tbl.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), _SURFACE_TINT),
                    ("BOX", (0, 0), (-1, -1), 0.5, _BORDER),
                    ("LINEBEFORE", (0, 0), (0, -1), 2.0, _GREEN),
                    ("LEFTPADDING", (0, 0), (-1, -1), 9),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ]
            )
        )
        story.append(ok_tbl)

    # --- Technical / Legal Note (flush aligned) ---
    story.append(Spacer(1, 5.5 * mm))
    note_tbl = Table(
        [
            [
                Paragraph(
                    "Nota técnica: Este relatório consolida evidências geoespaciais (WGS84 / EPSG:4326) "
                    "e cruzamentos realizados nas bases públicas locais (IBAMA, PRODES/INPE, FUNAI, ICMBio, "
                    "SICAR/CAR e MapBiomas) disponíveis na plataforma SojaCoin na data de emissão. "
                    "O arquivo GeoJSON anexo segue as especificações técnicas do portal TRACES NT da "
                    "Comissão Europeia. Este documento apoia a diligência devida (due diligence), mas não "
                    "substitui a submissão formal da DDS no TRACES NT nem parecer jurídico vinculante.",
                    styles["disclaimer"],
                )
            ]
        ],
        colWidths=[content_width],
        hAlign="LEFT",
    )
    note_tbl.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(note_tbl)

    footer_text = f"SojaCoin · Relatório EUDR · {summary.get('reference', '')} · Regulamento (UE) 2023/1115"
    doc.build(
        story,
        canvasmaker=lambda *args, **kwargs: _NumberedFooterCanvas(
            *args, footer_left=footer_text, **kwargs
        ),
    )
    return buffer.getvalue()


def make_eudr_filename_slug(label: str, *, fallback: str = "exportacao") -> str:
    """Return a clean, filesystem-safe ASCII slug for downloaded EUDR filenames."""
    slug = slugify(label or "")
    return slug[:60] if slug else fallback


def build_eudr_zip_bytes(
    *,
    geojson_bytes: bytes,
    summary: dict[str, Any],
    pdf_bytes: bytes,
    base_slug: str,
) -> bytes:
    """Bundle GeoJSON map, structured summary JSON, and PDF report into one ZIP archive."""
    prefix = f"eudr-{make_eudr_filename_slug(base_slug)}"
    summary_bytes = (json.dumps(summary, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}-mapa.geojson", geojson_bytes)
        zf.writestr(f"{prefix}-resumo-dds.json", summary_bytes)
        zf.writestr(f"{prefix}-relatorio.pdf", pdf_bytes)
    return buf.getvalue()


def build_eudr_export_response(
    farms: Any,
    *,
    scope_type: str,
    reference_label: str,
    base_slug: str,
    export_format: str = "zip",
    contract_info: dict[str, Any] | None = None,
) -> HttpResponse:
    """Return a scoped HTTP attachment response for ``zip``, ``geojson``, or ``pdf``."""
    from geomonitoring.services.eudr_export import build_dds_summary, build_traces_geojson

    fmt = (export_format or "zip").strip().lower()
    if fmt not in {"zip", "geojson", "pdf"}:
        return HttpResponseBadRequest("Formato de exportação inválido.")

    slug = make_eudr_filename_slug(base_slug)
    prefix = f"eudr-{slug}"
    geo_bundle = build_traces_geojson(farms)

    if fmt == "geojson":
        response = HttpResponse(
            geo_bundle.geojson_bytes,
            content_type="application/geo+json; charset=utf-8",
        )
        response["Content-Disposition"] = f'attachment; filename="{prefix}.geojson"'
        response["X-Content-Type-Options"] = "nosniff"
        return response

    summary = build_dds_summary(
        farms,
        scope_type=scope_type,
        reference_label=reference_label,
        contract_info=contract_info,
        geojson_result=geo_bundle,
    )
    pdf_bytes = build_eudr_dossier_pdf(summary)

    if fmt == "pdf":
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{prefix}.pdf"'
        response["X-Content-Type-Options"] = "nosniff"
        return response

    zip_bytes = build_eudr_zip_bytes(
        geojson_bytes=geo_bundle.geojson_bytes,
        summary=summary,
        pdf_bytes=pdf_bytes,
        base_slug=base_slug,
    )
    response = HttpResponse(zip_bytes, content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{prefix}.zip"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
