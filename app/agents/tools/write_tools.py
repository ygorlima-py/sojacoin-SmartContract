"""Human-in-the-Loop write ``@tool`` adapters using LangGraph ``interrupt()``.

Security invariants:
    1. Every tool validates live permissions, workspace scoping, and business-rule
       eligibility *before* emitting the approval preview via ``interrupt(...)``.
    2. ``interrupt(...)`` is ALWAYS called outside ``try/except Exception`` so
       LangGraph's internal pause exception is never swallowed.
    3. Mutations execute only after explicit approval, and always go through
       ``execute_toolkit_action`` with a live ``ExecutionContext`` so permissions
       revoked while waiting for approval still block execution.
"""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.types import interrupt

from agents.exceptions import AgentError, AgentPermissionError, AgentValidationError
from agents.toolkits import (
    BarterOrderToolkit,
    CPRToolkit,
    GeomonitoringToolkit,
    ProducerToolkit,
    TradingContractToolkit,
)
from agents.tools.base import (
    execute_toolkit_action,
    format_tool_error,
    get_execution_context_from_config,
)
from agents.tools.types import (
    BarterOrderCancelInput,
    ContractCancelInput,
    CPRCancelInput,
    FarmCreateInput,
    FarmUpdateInput,
    ProducerCreateInput,
    ProducerUpdateInput,
)
from barter.models import CPR, BarterOrder, TradingContract
from barter.services.cpr import get_cpr_cancel_block_reason
from barter.services.operations import (
    get_barter_order_cancel_block_reason,
    get_trading_contract_cancel_block_reason,
)
from companies.rules.permissions import has_module_permission
from geomonitoring.models import FarmProperty
from participants.models import Participant

_REJECTED_RESPONSE: dict[str, Any] = {
    "ok": False,
    "cancelled": True,
    "error_code": "approval_rejected",
    "error": "Ação cancelada pelo usuário. Nenhuma alteração foi realizada.",
}

_PRODUCER_FIELD_LABELS: dict[str, str] = {
    "person_type": "Tipo de pessoa",
    "name": "Nome / Razão social",
    "trade_name": "Nome fantasia",
    "document": "CPF / CNPJ",
    "phone": "Telefone",
    "email": "E-mail",
    "postal_code": "CEP",
    "street_address": "Endereço",
    "address_number": "Número",
    "neighborhood": "Bairro",
    "city": "Município",
    "state_uf": "UF",
    "notes": "Observações",
    "active": "Ativo",
}

_FARM_FIELD_LABELS: dict[str, str] = {
    "name": "Nome da fazenda",
    "participant_id": "Produtor vinculado",
    "unit_id": "Unidade",
    "state_registration": "Inscrição estadual",
    "car_code": "Código CAR",
    "car_status": "Status CAR",
    "municipality": "Município",
    "state_uf": "UF",
    "latitude": "Latitude",
    "longitude": "Longitude",
}

_CAR_STATUS_LABELS: dict[str, str] = dict(FarmProperty.CarStatus.choices)


def is_approval_granted(decision: Any) -> bool:
    """Interpret a human resume payload strictly; anything non-explicit rejects."""

    if decision is True:
        return True
    if isinstance(decision, dict):
        return decision.get("approved") is True
    return False


def _format_value(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "Sim" if value else "Não"
    return str(value)


def _format_bags(value: float | int) -> str:
    return f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " sc"


def _ensure_permission(config: RunnableConfig | None, flag: str) -> Any:
    ctx = get_execution_context_from_config(config)
    if not has_module_permission(ctx.membership, flag):
        raise AgentPermissionError("Você não tem permissão para realizar esta operação.")
    return ctx


def _build_create_fields(
    pairs: list[tuple[str, Any]],
) -> list[dict[str, str]]:
    return [
        {"label": label, "value": _format_value(val)}
        for label, val in pairs
        if val is not None and val != ""
    ]


def _build_diff_fields(
    updates: dict[str, Any],
    current_values: dict[str, Any],
    labels: dict[str, str],
) -> list[dict[str, str]]:
    fields: list[dict[str, str]] = []
    for key, new_val in updates.items():
        if new_val is None or key not in labels:
            continue
        old_val = current_values.get(key)
        if _format_value(old_val) != _format_value(new_val):
            fields.append(
                {
                    "label": labels[key],
                    "before": _format_value(old_val),
                    "after": _format_value(new_val),
                }
            )
    return fields


def _mask_document_preview(raw_doc: str) -> str:
    digits = "".join(ch for ch in (raw_doc or "") if ch.isdigit() or ch.isalpha())
    if len(digits) == 11:
        return f"***.{digits[3:6]}.{digits[6:9]}-**"
    if len(digits) == 14:
        return f"{digits[:2]}.***.***/{digits[8:12]}-**"
    return raw_doc or "—"


def _prepare_producer_create_preview(
    config: RunnableConfig | None,
    args: dict[str, Any],
) -> dict[str, Any]:
    _ensure_permission(config, "can_manage_producers")
    return {
        "action": "create_producer",
        "title": "Cadastrar produtor",
        "summary": f"Cadastrar novo produtor: {args['name']}",
        "target_label": args["name"],
        "risk": "low",
        "fields": _build_create_fields(
            [
                ("Tipo de pessoa", args.get("person_type", "PF")),
                ("Nome / Razão social", args["name"]),
                ("Nome fantasia", args.get("trade_name")),
                ("CPF / CNPJ", _mask_document_preview(args["document"])),
                ("Telefone", args.get("phone")),
                ("E-mail", args.get("email")),
                ("CEP", args["postal_code"]),
                ("Endereço", f"{args['street_address']}, {args['address_number']} — {args['neighborhood']}"),
                ("Município / UF", f"{args['city']}/{args['state_uf']}"),
                ("Ativo", args.get("active", True)),
            ]
        ),
    }


def _prepare_producer_update_preview(
    config: RunnableConfig | None,
    participant_id: int,
    updates: dict[str, Any],
) -> dict[str, Any]:
    ctx = _ensure_permission(config, "can_manage_producers")
    tk = ProducerToolkit(ctx)
    producer = tk.get_object_or_not_found(tk._base_queryset(), pk=participant_id)
    current = {
        "person_type": producer.person_type,
        "name": producer.name,
        "trade_name": producer.trade_name,
        "document": producer.formatted_document,
        "phone": producer.phone,
        "email": producer.email,
        "postal_code": producer.formatted_postal_code,
        "street_address": producer.street_address,
        "address_number": producer.address_number,
        "neighborhood": producer.neighborhood,
        "city": producer.city,
        "state_uf": producer.state_uf,
        "notes": producer.notes,
        "active": producer.active,
    }
    display_updates = dict(updates)
    if display_updates.get("document"):
        display_updates["document"] = _mask_document_preview(display_updates["document"])
        current["document"] = _mask_document_preview(producer.document)
    fields = _build_diff_fields(display_updates, current, _PRODUCER_FIELD_LABELS)
    if not fields and updates.get("unit_ids") is None:
        raise AgentValidationError("Nenhuma alteração foi informada para este produtor.")
    if updates.get("unit_ids") is not None:
        fields.append({"label": "Unidades vinculadas", "before": "Atual", "after": "Lista atualizada"})
    return {
        "action": "update_producer",
        "title": "Atualizar produtor",
        "summary": f"Atualizar cadastro de {producer.name}",
        "target_label": producer.name,
        "risk": "low",
        "fields": fields,
    }


def _prepare_farm_create_preview(
    config: RunnableConfig | None,
    args: dict[str, Any],
) -> dict[str, Any]:
    ctx = _ensure_permission(config, "can_manage_producers")
    tk = GeomonitoringToolkit(ctx)
    participant = tk._resolve_farm_participant(args.get("participant_id"))
    unit = tk._resolve_farm_unit(args.get("unit_id"))
    car_status = str(args.get("car_status") or FarmProperty.CarStatus.NOT_INFORMED)
    location_label = ""
    if args.get("latitude") is not None and args.get("longitude") is not None:
        location_label = f"{args['latitude']:.6f}, {args['longitude']:.6f}"
    return {
        "action": "create_farm",
        "title": "Cadastrar fazenda",
        "summary": f"Cadastrar nova fazenda: {args['name']}",
        "target_label": args["name"],
        "risk": "low",
        "fields": _build_create_fields(
            [
                ("Nome da fazenda", args["name"]),
                ("Produtor vinculado", participant.name if participant else None),
                ("Unidade", unit.name if unit else None),
                ("Município / UF", f"{args.get('municipality') or ''}/{args.get('state_uf') or ''}".strip("/")),
                ("Código CAR", args.get("car_code")),
                ("Status CAR", _CAR_STATUS_LABELS.get(car_status, car_status)),
                ("Inscrição estadual", args.get("state_registration")),
                ("Coordenadas", location_label),
            ]
        ),
    }


def _prepare_farm_update_preview(
    config: RunnableConfig | None,
    farm_id: int,
    updates: dict[str, Any],
    *,
    clear_participant: bool,
) -> dict[str, Any]:
    ctx = _ensure_permission(config, "can_manage_producers")
    tk = GeomonitoringToolkit(ctx)
    farm = tk.get_object_or_not_found(tk._farms_queryset(), pk=farm_id)
    if clear_participant and updates.get("participant_id") is not None:
        raise AgentValidationError(
            "Não informe um produtor e 'clear_participant=True' ao mesmo tempo."
        )
    current = {
        "name": farm.name,
        "participant_id": farm.participant.name if farm.participant_id else "",
        "unit_id": farm.unit.name if farm.unit_id else "",
        "state_registration": farm.state_registration,
        "car_code": farm.car_code,
        "car_status": _CAR_STATUS_LABELS.get(farm.car_status, farm.car_status),
        "municipality": farm.municipality,
        "state_uf": farm.state_uf,
        "latitude": round(float(farm.location.y), 6) if farm.location else None,
        "longitude": round(float(farm.location.x), 6) if farm.location else None,
    }
    display_updates = dict(updates)
    if clear_participant:
        display_updates["participant_id"] = "Desvinculado"
    elif updates.get("participant_id") is not None:
        new_p = tk._resolve_farm_participant(updates["participant_id"])
        display_updates["participant_id"] = new_p.name if new_p else ""
    if updates.get("unit_id") is not None:
        new_u = tk._resolve_farm_unit(updates["unit_id"])
        display_updates["unit_id"] = new_u.name if new_u else ""
    if updates.get("car_status") is not None:
        display_updates["car_status"] = _CAR_STATUS_LABELS.get(
            updates["car_status"], updates["car_status"]
        )
    fields = _build_diff_fields(display_updates, current, _FARM_FIELD_LABELS)
    if not fields:
        raise AgentValidationError("Nenhuma alteração foi informada para esta fazenda.")
    return {
        "action": "update_farm",
        "title": "Atualizar fazenda",
        "summary": f"Atualizar cadastro da fazenda {farm.name}",
        "target_label": farm.name,
        "risk": "low",
        "fields": fields,
    }


def _prepare_cancel_order_preview(
    config: RunnableConfig | None,
    order_id: int,
) -> dict[str, Any]:
    ctx = _ensure_permission(config, "can_manage_orders")
    tk = BarterOrderToolkit(ctx)
    order: BarterOrder = tk.get_object_or_not_found(tk._base_queryset(), pk=order_id)
    block_reason = get_barter_order_cancel_block_reason(order)
    if block_reason:
        raise AgentValidationError(str(block_reason))
    return {
        "action": "cancel_barter_order",
        "title": "Cancelar pedido de barter",
        "summary": f"Cancelar pedido {order.order_number} ({order.participant.name})",
        "target_label": order.order_number,
        "risk": "medium",
        "fields": [
            {"label": "Pedido", "value": order.order_number},
            {"label": "Produtor", "value": order.participant.name},
            {"label": "Volume", "value": _format_bags(order.locked_bags)},
            {"label": "Status atual", "value": str(order.get_status_display())},
            {"label": "Novo status", "value": "Cancelado"},
        ],
    }


def _prepare_cancel_cpr_preview(
    config: RunnableConfig | None,
    cpr_id: int,
) -> dict[str, Any]:
    ctx = _ensure_permission(config, "can_manage_cprs")
    tk = CPRToolkit(ctx)
    cpr: CPR = tk.get_object_or_not_found(tk._base_queryset(), pk=cpr_id)
    block_reason = get_cpr_cancel_block_reason(cpr)
    if block_reason:
        raise AgentValidationError(str(block_reason))
    return {
        "action": "cancel_cpr",
        "title": "Cancelar CPR",
        "summary": f"Cancelar CPR {cpr.cpr_number} ({cpr.participant.name})",
        "target_label": cpr.cpr_number,
        "risk": "medium",
        "fields": [
            {"label": "CPR", "value": cpr.cpr_number},
            {"label": "Produtor", "value": cpr.participant.name},
            {"label": "Volume", "value": _format_bags(cpr.initial_bags)},
            {"label": "Status atual", "value": str(cpr.get_status_display())},
            {"label": "Novo status", "value": "Cancelada"},
        ],
    }


def _prepare_cancel_contract_preview(
    config: RunnableConfig | None,
    contract_id: int,
) -> dict[str, Any]:
    ctx = _ensure_permission(config, "can_manage_contracts")
    tk = TradingContractToolkit(ctx)
    contract: TradingContract = tk.get_object_or_not_found(
        tk._base_queryset(), pk=contract_id
    )
    block_reason = get_trading_contract_cancel_block_reason(contract)
    if block_reason:
        raise AgentValidationError(str(block_reason))
    return {
        "action": "cancel_trading_contract",
        "title": "Cancelar contrato CCV",
        "summary": f"Cancelar contrato {contract.contract_number} ({contract.trading_name})",
        "target_label": contract.contract_number,
        "risk": "medium",
        "fields": [
            {"label": "Contrato", "value": contract.contract_number},
            {"label": "Trading", "value": contract.trading_name},
            {"label": "Volume alocado", "value": _format_bags(contract.assigned_to_revenda_bags)},
            {"label": "Status atual", "value": str(contract.get_status_display())},
            {"label": "Novo status", "value": "Cancelado"},
        ],
    }


@tool(args_schema=ProducerCreateInput)
def create_producer(
    config: RunnableConfig,
    name: str,
    document: str,
    postal_code: str,
    street_address: str,
    address_number: str,
    neighborhood: str,
    city: str,
    state_uf: str,
    person_type: str = "PF",
    trade_name: str = "",
    phone: str = "",
    email: str = "",
    notes: str = "",
    active: bool = True,
    unit_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Propose creating a new producer; pauses for explicit human approval before saving."""

    payload = {
        "name": name,
        "document": document,
        "postal_code": postal_code,
        "street_address": street_address,
        "address_number": address_number,
        "neighborhood": neighborhood,
        "city": city,
        "state_uf": state_uf,
        "person_type": person_type,
        "trade_name": trade_name,
        "phone": phone,
        "email": email,
        "notes": notes,
        "active": active,
        "unit_ids": unit_ids,
    }
    try:
        preview = _prepare_producer_create_preview(config, payload)
    except Exception as error:
        return format_tool_error(error)

    if not is_approval_granted(interrupt(preview)):
        return dict(_REJECTED_RESPONSE)
    return execute_toolkit_action(config, ProducerToolkit, lambda tk: tk.create(**payload))


@tool(args_schema=ProducerUpdateInput)
def update_producer(
    config: RunnableConfig,
    participant_id: int,
    person_type: str | None = None,
    name: str | None = None,
    trade_name: str | None = None,
    document: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    postal_code: str | None = None,
    street_address: str | None = None,
    address_number: str | None = None,
    neighborhood: str | None = None,
    city: str | None = None,
    state_uf: str | None = None,
    notes: str | None = None,
    active: bool | None = None,
    unit_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Propose updating a producer; pauses for explicit human approval showing before/after."""

    updates = {
        "person_type": person_type,
        "name": name,
        "trade_name": trade_name,
        "document": document,
        "phone": phone,
        "email": email,
        "postal_code": postal_code,
        "street_address": street_address,
        "address_number": address_number,
        "neighborhood": neighborhood,
        "city": city,
        "state_uf": state_uf,
        "notes": notes,
        "active": active,
        "unit_ids": unit_ids,
    }
    try:
        preview = _prepare_producer_update_preview(config, participant_id, updates)
    except Exception as error:
        return format_tool_error(error)

    if not is_approval_granted(interrupt(preview)):
        return dict(_REJECTED_RESPONSE)
    return execute_toolkit_action(
        config,
        ProducerToolkit,
        lambda tk: tk.update(participant_id=participant_id, **updates),
    )


@tool(args_schema=FarmCreateInput)
def create_farm(
    config: RunnableConfig,
    name: str,
    participant_id: int | None = None,
    unit_id: int | None = None,
    state_registration: str = "",
    car_code: str = "",
    car_status: str = "not_informed",
    municipality: str = "",
    state_uf: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> dict[str, Any]:
    """Propose creating a new rural farm property; pauses for explicit human approval."""

    payload = {
        "name": name,
        "participant_id": participant_id,
        "unit_id": unit_id,
        "state_registration": state_registration,
        "car_code": car_code,
        "car_status": car_status,
        "municipality": municipality,
        "state_uf": state_uf or "",
        "latitude": latitude,
        "longitude": longitude,
    }
    try:
        preview = _prepare_farm_create_preview(config, payload)
    except Exception as error:
        return format_tool_error(error)

    if not is_approval_granted(interrupt(preview)):
        return dict(_REJECTED_RESPONSE)
    return execute_toolkit_action(
        config, GeomonitoringToolkit, lambda tk: tk.create(**payload)
    )


@tool(args_schema=FarmUpdateInput)
def update_farm(
    config: RunnableConfig,
    farm_id: int,
    name: str | None = None,
    participant_id: int | None = None,
    clear_participant: bool = False,
    unit_id: int | None = None,
    state_registration: str | None = None,
    car_code: str | None = None,
    car_status: str | None = None,
    municipality: str | None = None,
    state_uf: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> dict[str, Any]:
    """Propose updating a rural farm property; pauses for explicit human approval."""

    updates = {
        "name": name,
        "participant_id": participant_id,
        "unit_id": unit_id,
        "state_registration": state_registration,
        "car_code": car_code,
        "car_status": car_status,
        "municipality": municipality,
        "state_uf": state_uf,
        "latitude": latitude,
        "longitude": longitude,
    }
    try:
        preview = _prepare_farm_update_preview(
            config,
            farm_id,
            updates,
            clear_participant=clear_participant,
        )
    except Exception as error:
        return format_tool_error(error)

    if not is_approval_granted(interrupt(preview)):
        return dict(_REJECTED_RESPONSE)
    return execute_toolkit_action(
        config,
        GeomonitoringToolkit,
        lambda tk: tk.update(
            farm_id=farm_id,
            clear_participant=clear_participant,
            **updates,
        ),
    )


@tool(args_schema=BarterOrderCancelInput)
def cancel_barter_order(
    config: RunnableConfig,
    order_id: int,
) -> dict[str, Any]:
    """Propose canceling an eligible barter order; pauses for explicit human approval."""

    try:
        preview = _prepare_cancel_order_preview(config, order_id)
    except Exception as error:
        return format_tool_error(error)

    if not is_approval_granted(interrupt(preview)):
        return dict(_REJECTED_RESPONSE)
    return execute_toolkit_action(
        config, BarterOrderToolkit, lambda tk: tk.cancel(order_id=order_id)
    )


@tool(args_schema=CPRCancelInput)
def cancel_cpr(
    config: RunnableConfig,
    cpr_id: int,
) -> dict[str, Any]:
    """Propose canceling an eligible CPR; pauses for explicit human approval."""

    try:
        preview = _prepare_cancel_cpr_preview(config, cpr_id)
    except Exception as error:
        return format_tool_error(error)

    if not is_approval_granted(interrupt(preview)):
        return dict(_REJECTED_RESPONSE)
    return execute_toolkit_action(config, CPRToolkit, lambda tk: tk.cancel(cpr_id=cpr_id))


@tool(args_schema=ContractCancelInput)
def cancel_trading_contract(
    config: RunnableConfig,
    contract_id: int,
) -> dict[str, Any]:
    """Propose canceling an eligible trading contract (CCV); pauses for human approval."""

    try:
        preview = _prepare_cancel_contract_preview(config, contract_id)
    except Exception as error:
        return format_tool_error(error)

    if not is_approval_granted(interrupt(preview)):
        return dict(_REJECTED_RESPONSE)
    return execute_toolkit_action(
        config,
        TradingContractToolkit,
        lambda tk: tk.cancel(contract_id=contract_id),
    )


WRITE_TOOLS = (
    create_producer,
    update_producer,
    create_farm,
    update_farm,
    cancel_barter_order,
    cancel_cpr,
    cancel_trading_contract,
)
