"""Forms for managing ERP farms (`FarmProperty`) and agricultural plots (`FieldPlot`)."""

from typing import Any

from django import forms
from django.utils.translation import gettext_lazy as _

from companies.models import Company, CompanyMembership, Unit
from companies.rules.permissions import (
    effective_visibility_scope,
    get_accessible_units,
    visible_participants_for_membership,
)
from companies.services.ownership import configure_responsible_user_field
from geomonitoring.models import FarmProperty
from geomonitoring.rules import visible_farms_for_user
from geomonitoring.types import FarmPropertyInput
from participants.models import Participant

GEO_INPUT_CLASSES = (
    "h-[38px] w-full rounded-[7px] border border-[#E2E5DE] bg-white "
    "px-[11px] text-[13px] text-[#17211A] outline-none transition "
    "focus:border-[#1E6B3C] focus:ring-2 focus:ring-[#1E6B3C]/15"
)
GEO_SELECT_CLASSES = (
    f"{GEO_INPUT_CLASSES} appearance-none pr-8"
)
GEO_CHECKBOX_CLASSES = (
    "h-4 w-4 rounded border-[#CBD2C8] text-[#1E6B3C] focus:ring-2 focus:ring-[#1E6B3C]/25"
)


class ErpFarmPropertyForm(forms.Form):
    """Collect and validate company `FarmProperty` attributes before calling `farms.py`."""

    name = forms.CharField(
        max_length=150,
        label=_("Nome da fazenda"),
        widget=forms.TextInput(attrs={"placeholder": _("Ex.: Fazenda Santa Maria")}),
    )
    participant = forms.ModelChoiceField(
        queryset=Participant.objects.none(),
        required=False,
        empty_label=_("Sem vínculo com participante no momento"),
        label=_("Produtor participante (ERP)"),
        help_text=_("Opcional. Lista apenas produtores visíveis para você."),
    )
    unit = forms.ModelChoiceField(
        queryset=Unit.objects.none(),
        required=False,
        empty_label=_("Matriz / Geral (todas as filiais)"),
        label=_("Filial / Unidade"),
        help_text=_("Define qual filial administra esta fazenda."),
    )
    producer_name = forms.CharField(
        max_length=150,
        required=False,
        label=_("Nome do responsável / observação"),
        help_text=_("Opcional. Preenchido livremente quando não houver participante vinculado."),
        widget=forms.TextInput(attrs={"placeholder": _("Nome completo do produtor ou responsável")}),
    )
    state_registration = forms.CharField(
        max_length=32,
        required=False,
        label=_("Inscrição Estadual (IE)"),
        widget=forms.TextInput(attrs={"placeholder": _("Ex.: 13.456.789-0")}),
    )
    car_code = forms.CharField(
        max_length=64,
        required=False,
        label=_("Código CAR"),
        widget=forms.TextInput(attrs={"placeholder": _("Ex.: MT-5107909-...")}),
    )
    car_status = forms.ChoiceField(
        choices=FarmProperty.CarStatus.choices,
        initial=FarmProperty.CarStatus.NOT_INFORMED,
        label=_("Situação do CAR"),
    )
    state_uf = forms.ChoiceField(
        choices=(("", _("Selecione a UF")), *Unit.BrazilianState.choices),
        required=False,
        label=_("UF"),
    )
    municipality = forms.CharField(
        max_length=120,
        required=False,
        label=_("Município"),
        widget=forms.TextInput(attrs={"placeholder": _("Ex.: Sorriso")}),
    )
    latitude = forms.DecimalField(
        max_digits=9,
        decimal_places=6,
        min_value=-90,
        max_value=90,
        required=False,
        label=_("Latitude"),
        widget=forms.NumberInput(attrs={"step": "0.000001", "placeholder": "-12.542500"}),
    )
    longitude = forms.DecimalField(
        max_digits=9,
        decimal_places=6,
        min_value=-180,
        max_value=180,
        required=False,
        label=_("Longitude"),
        widget=forms.NumberInput(attrs={"step": "0.000001", "placeholder": "-55.721100"}),
    )

    def __init__(
        self,
        *args: Any,
        company: Company,
        membership: CompanyMembership | None = None,
        current_responsible_user_id: int | None = None,
        **kwargs: Any,
    ) -> None:
        """Scope participant and unit choices to `company` / `membership`."""
        super().__init__(*args, **kwargs)
        self.company = company
        self.membership = membership

        configure_responsible_user_field(
            self,
            company=company,
            membership=membership,
            current_user_id=current_responsible_user_id,
            actor_user_id=membership.user_id if membership is not None else None,
            field_class=GEO_SELECT_CLASSES,
        )

        if membership is not None:
            self.fields["participant"].queryset = visible_participants_for_membership(
                membership
            ).order_by("name")
            accessible_units = get_accessible_units(membership, active_only=True)
            self.fields["unit"].queryset = accessible_units
            if effective_visibility_scope(membership) != CompanyMembership.VisibilityScope.ALL_UNITS:
                unit_list = list(accessible_units)
                self.fields["unit"].empty_label = _("Selecione a filial")
                self.fields["unit"].required = bool(unit_list)
                if not self.is_bound and len(unit_list) == 1:
                    self.initial.setdefault("unit", unit_list[0].pk)
        else:
            self.fields["participant"].queryset = Participant.objects.filter(
                company=company
            ).order_by("name")
            self.fields["unit"].queryset = Unit.objects.filter(
                company=company, active=True
            ).order_by("name")

        for name, field in self.fields.items():
            if isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = GEO_SELECT_CLASSES
            else:
                field.widget.attrs["class"] = GEO_INPUT_CLASSES

        self.fields["latitude"].widget.attrs["id"] = "farm-map-latitude"
        self.fields["longitude"].widget.attrs["id"] = "farm-map-longitude"

    def clean(self) -> dict[str, Any]:
        """Ensure latitude and longitude are either both supplied or both omitted."""
        cleaned = super().clean()
        lat = cleaned.get("latitude")
        lon = cleaned.get("longitude")
        if (lat is None) ^ (lon is None):
            raise forms.ValidationError(
                _("Informe tanto a latitude quanto a longitude ou deixe ambas em branco.")
            )
        return cleaned

    def to_service_input(self) -> FarmPropertyInput:
        """Convert cleaned form data into the typed `FarmPropertyInput` service DTO."""
        return FarmPropertyInput(
            name=self.cleaned_data["name"],
            producer_name=self.cleaned_data.get("producer_name", ""),
            state_registration=self.cleaned_data.get("state_registration", ""),
            car_code=self.cleaned_data.get("car_code", ""),
            car_status=self.cleaned_data.get("car_status") or FarmProperty.CarStatus.NOT_INFORMED,
            municipality=self.cleaned_data.get("municipality", ""),
            state_uf=self.cleaned_data.get("state_uf", ""),
            latitude=self.cleaned_data.get("latitude"),
            longitude=self.cleaned_data.get("longitude"),
        )


class FieldPlotUploadForm(forms.Form):
    """Upload one geospatial file (`.geojson`, `.kml`, `.kmz`, or `.zip` Shapefile)."""

    geo_file = forms.FileField(
        label=_("Arquivo geoespacial do(s) talhão(ões)"),
        help_text=_(
            "Formatos aceitos: .geojson, .json, .kml, .kmz ou .zip (Shapefile com .shp, .shx e .dbf). "
            "Arquivos com múltiplos polígonos criam um talhão por polígono automaticamente."
        ),
        widget=forms.ClearableFileInput(
            attrs={
                "accept": ".geojson,.json,.kml,.kmz,.zip",
                "id": "plot-geo-file-input",
            }
        ),
    )
    custom_name = forms.CharField(
        max_length=120,
        required=False,
        label=_("Nome do talhão (opcional)"),
        help_text=_(
            "Se o arquivo tiver vários talhões, o sistema usa os nomes internos do arquivo "
            "ou este prefixo numerado."
        ),
        widget=forms.TextInput(attrs={"placeholder": _("Ex.: Talhão Pivô Central")}),
    )
    is_monitoring_active = forms.BooleanField(
        required=False,
        initial=True,
        label=_("Ativar monitoramento NDVI periódico (a cada 7 dias)"),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["custom_name"].widget.attrs["class"] = GEO_INPUT_CLASSES
        self.fields["is_monitoring_active"].widget.attrs["class"] = GEO_CHECKBOX_CLASSES


class FieldPlotDrawForm(forms.Form):
    """Create one or more plots directly from Leaflet polygon drawing GeoJSON."""

    geojson_payload = forms.CharField(
        widget=forms.HiddenInput(attrs={"id": "plot-draw-geojson-input"}),
        error_messages={"required": _("Desenhe ao menos um polígono no mapa antes de salvar.")},
    )
    custom_name = forms.CharField(
        max_length=120,
        required=True,
        label=_("Nome do talhão"),
        widget=forms.TextInput(attrs={"placeholder": _("Ex.: Talhão Sede Norte")}),
    )
    is_monitoring_active = forms.BooleanField(
        required=False,
        initial=True,
        label=_("Ativar monitoramento NDVI periódico (a cada 7 dias)"),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["custom_name"].widget.attrs["class"] = GEO_INPUT_CLASSES
        self.fields["is_monitoring_active"].widget.attrs["class"] = GEO_CHECKBOX_CLASSES


class FieldPlotEditForm(forms.Form):
    """Edit metadata, farm transfer within company, NDVI state, or redrawn geometry of a plot."""

    name = forms.CharField(
        max_length=120,
        label=_("Nome do talhão"),
        widget=forms.TextInput(attrs={"placeholder": _("Ex.: Talhão 01")}),
    )
    farm_property = forms.ModelChoiceField(
        queryset=FarmProperty.objects.none(),
        label=_("Fazenda vinculada"),
        help_text=_("Transfira o talhão apenas entre fazendas desta mesma empresa."),
    )
    is_monitoring_active = forms.BooleanField(
        required=False,
        label=_("Monitoramento NDVI ativo (a cada 7 dias)"),
    )
    geojson_payload = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"id": "plot-edit-geojson-input"}),
    )

    def __init__(self, *args: Any, user: Any, company: Company, **kwargs: Any) -> None:
        """Restrict target farms to those owned by `company` and apply SojaCoin form styling."""
        super().__init__(*args, **kwargs)
        self.fields["farm_property"].queryset = visible_farms_for_user(user, company=company).order_by("name")

        for field_name, field in self.fields.items():
            if field_name == "geojson_payload":
                continue
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs["class"] = GEO_CHECKBOX_CLASSES
            elif isinstance(field.widget, forms.Select):
                field.widget.attrs["class"] = GEO_SELECT_CLASSES
            else:
                field.widget.attrs["class"] = GEO_INPUT_CLASSES
