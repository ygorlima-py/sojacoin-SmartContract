"""Normalization and validation helpers for shared identifiers."""

import re


def normalize_cnpj(value: str) -> str:
    """Return the canonical CNPJ/CPF identifier without punctuation and in uppercase."""

    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def _cnpj_character_value(character: str) -> int:
    """Map an alphanumeric CNPJ character to its check-digit value."""

    # The alphanumeric CNPJ maps ASCII characters by subtracting 48:
    # digits keep values 0-9 and A-Z map to 17-42.
    return ord(character) - 48


def _cnpj_check_digit(characters: str, weights: tuple[int, ...]) -> int:
    """Calculate one CNPJ check digit from its characters and weights."""

    total = sum(
        _cnpj_character_value(character) * weight
        for character, weight in zip(characters, weights)
    )
    remainder = total % 11
    return 0 if remainder < 2 else 11 - remainder


def is_valid_cnpj(value: str) -> bool:
    """Return whether a normalized alphanumeric CNPJ has valid check digits."""

    if not re.fullmatch(r"[A-Z0-9]{12}\d{2}", value):
        return False

    first_digit = _cnpj_check_digit(value[:12], (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))
    second_digit = _cnpj_check_digit(
        value[:12] + str(first_digit),
        (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2),
    )
    return value[-2:] == f"{first_digit}{second_digit}"


def is_valid_cpf(value: str) -> bool:
    """Return whether an 11-digit CPF has valid mod-11 check digits."""

    if len(value) != 11 or not value.isdigit() or len(set(value)) == 1:
        return False
    for limit in (9, 10):
        total = sum(
            int(value[idx]) * (limit + 1 - idx) for idx in range(limit)
        )
        digit = (total * 10) % 11
        if digit == 10:
            digit = 0
        if int(value[limit]) != digit:
            return False
    return True


def is_valid_cpf_or_cnpj(value: str) -> bool:
    """Validate a normalized 11-digit CPF or 14-char CNPJ."""

    if len(value) == 11:
        return is_valid_cpf(value)
    if len(value) == 14:
        return is_valid_cnpj(value)
    return False


def format_cnpj_display(value: str) -> str:
    """Format a 14-char normalized CNPJ as XX.XXX.XXX/XXXX-XX when possible."""

    normalized = normalize_cnpj(value or "")
    if len(normalized) == 14:
        return (
            f"{normalized[:2]}.{normalized[2:5]}.{normalized[5:8]}/"
            f"{normalized[8:12]}-{normalized[12:14]}"
        )
    return (value or "").strip()


def format_tax_document_display(value: str) -> str:
    """Format a normalized CPF (11 digits) or CNPJ (14 chars) for display."""

    normalized = normalize_cnpj(value or "")
    if len(normalized) == 11:
        return f"{normalized[:3]}.{normalized[3:6]}.{normalized[6:9]}-{normalized[9:11]}"
    if len(normalized) == 14:
        return format_cnpj_display(normalized)
    return (value or "").strip()


def normalize_postal_code(value: str) -> str:
    """Strip non-digits from a Brazilian CEP string."""

    return re.sub(r"\D", "", value or "")


def format_postal_code_display(value: str) -> str:
    """Format an 8-digit Brazilian CEP as XXXXX-XXX."""

    normalized = normalize_postal_code(value)
    if len(normalized) == 8:
        return f"{normalized[:5]}-{normalized[5:]}"
    return (value or "").strip()


def normalize_wallet_address(value: str) -> str:
    """Return a public EVM address in a stable lowercase representation."""

    return (value or "").strip().lower()


def is_valid_wallet_address(value: str) -> bool:
    """Return whether a value is a canonical 20-byte EVM address."""

    return bool(re.fullmatch(r"0x[0-9a-f]{40}", value))


def normalize_bytes32_hash(value: str) -> str:
    """Return a hexadecimal bytes32 value in a stable lowercase form."""

    return (value or "").strip().lower()


def is_valid_bytes32_hash(value: str) -> bool:
    """Return whether a value is a 32-byte hexadecimal hash."""

    return bool(re.fullmatch(r"0x[0-9a-f]{64}", value))


def normalize_transaction_hash(value: str) -> str:
    """Return a transaction hash in the same canonical form as bytes32."""

    return normalize_bytes32_hash(value)


def is_valid_transaction_hash(value: str) -> bool:
    """Return whether a value is a canonical 32-byte transaction hash."""

    return is_valid_bytes32_hash(value)
