"""Admin-defined custom metadata fields: definitions and value validation."""

import ipaddress
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

MAX_TEXT_LENGTH = 500
MAX_CHOICES = 100
_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MAC_FORMATS = (
    re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$"),
    re.compile(r"^[0-9a-f]{2}(-[0-9a-f]{2}){5}$"),
    re.compile(r"^[0-9a-f]{4}(\.[0-9a-f]{4}){2}$"),
    re.compile(r"^[0-9a-f]{12}$"),
)
_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$", re.ASCII)
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$", re.ASCII)
_TRUE_VALUES = frozenset({"true", "on", "1", "yes"})
_FALSE_VALUES = frozenset({"false", "off", "0", "no", ""})


class FieldType(StrEnum):
    """Supported value types for custom metadata fields."""

    TEXT = "text"
    NUMBER = "number"
    DATE = "date"
    BOOLEAN = "boolean"
    CHOICE = "choice"
    MAC_ADDRESS = "mac_address"
    IP_ADDRESS = "ip_address"

    @property
    def label(self) -> str:
        """Return the human-readable type name."""
        return _FIELD_TYPE_LABELS[self]


_FIELD_TYPE_LABELS = {
    FieldType.TEXT: "Text",
    FieldType.NUMBER: "Number",
    FieldType.DATE: "Date",
    FieldType.BOOLEAN: "Yes / no",
    FieldType.CHOICE: "Choice list",
    FieldType.MAC_ADDRESS: "MAC address",
    FieldType.IP_ADDRESS: "IP address",
}


@dataclass(frozen=True)
class FieldDefinition:
    """An active custom field that asset values are validated against."""

    key: str
    label: str
    field_type: FieldType
    required: bool = False
    choices: tuple[str, ...] = ()


class MetadataValidationError(ValueError):
    """Raised when values fail validation; ``errors`` maps key to message."""

    def __init__(self, errors: Mapping[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = dict(errors)


def slugify_key(text: str) -> str:
    """Derive a field key (lowercase ASCII, underscores) from a label or raw key.

    Accents are folded (``Größe`` becomes ``grosse``); characters with no
    Latin equivalent are dropped, which may leave an empty key.
    """
    folded = unicodedata.normalize("NFKD", text.strip().casefold())
    ascii_only = folded.encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_only).strip("_")
    if slug and not slug[0].isalpha():
        slug = f"f_{slug}"
    return slug[:64]


def validate_field_key(key: str) -> str | None:
    """Return an error message when ``key`` is not a valid field key, else None."""
    if not key:
        return "Enter a key using letters a-z, digits and underscores."
    if not _KEY_PATTERN.match(key):
        return "Use lowercase letters, digits and underscores, starting with a letter."
    return None


def parse_choices(raw: str) -> tuple[str, ...]:
    """Split comma- or newline-separated choices, dropping blanks and duplicates.

    Duplicates are detected ignoring case; the first spelling wins.
    """
    seen: dict[str, str] = {}
    for part in re.split(r"[,\n]", raw):
        value = part.strip()
        if value:
            seen.setdefault(value.casefold(), value)
    return tuple(seen.values())


def validate_choices(field_type: FieldType, choices: tuple[str, ...]) -> str | None:
    """Return an error when ``choices`` do not suit ``field_type``, else None."""
    if field_type is FieldType.CHOICE:
        if not choices:
            return "Choice fields need at least one option."
        if len(choices) > MAX_CHOICES:
            return f"At most {MAX_CHOICES} options are allowed."
    elif choices:
        return "Only choice fields can have options."
    return None


def normalize_mac(raw: str) -> str:
    """Normalize a MAC address to ``AA:BB:CC:DD:EE:FF``; raise ValueError if invalid.

    Accepts colon or dash pairs, Cisco dotted quads, or 12 bare hex digits.
    """
    candidate = raw.strip().lower()
    if not any(pattern.match(candidate) for pattern in _MAC_FORMATS):
        raise ValueError("Enter a MAC address like AA:BB:CC:DD:EE:FF.")
    hex_only = re.sub(r"[:.\-]", "", candidate)
    return ":".join(hex_only[i : i + 2] for i in range(0, 12, 2)).upper()


def _coerce(definition: FieldDefinition, raw: str) -> Any:
    """Convert one raw string to the stored value for ``definition``."""
    match definition.field_type:
        case FieldType.TEXT:
            if len(raw) > MAX_TEXT_LENGTH:
                raise ValueError(f"Must be at most {MAX_TEXT_LENGTH} characters.")
            return raw
        case FieldType.NUMBER:
            if not _NUMBER.match(raw):
                raise ValueError("Enter a number, like 16 or 2.5.")
            try:
                return int(raw)
            except ValueError:
                pass
            number = float(raw)
            if number != number or number in (float("inf"), float("-inf")):
                raise ValueError("Enter a finite number.")
            return number
        case FieldType.DATE:
            if not _ISO_DATE.match(raw):
                raise ValueError("Enter a date as YYYY-MM-DD.")
            try:
                return date.fromisoformat(raw).isoformat()
            except ValueError:
                raise ValueError("Enter a date as YYYY-MM-DD.") from None
        case FieldType.BOOLEAN:
            lowered = raw.lower()
            if lowered in _TRUE_VALUES:
                return True
            if lowered in _FALSE_VALUES:
                return False
            raise ValueError("Enter yes or no.")
        case FieldType.CHOICE:
            if raw not in definition.choices:
                raise ValueError("Pick one of the listed options.")
            return raw
        case FieldType.MAC_ADDRESS:
            return normalize_mac(raw)
        case FieldType.IP_ADDRESS:
            try:
                return str(ipaddress.ip_address(raw))
            except ValueError:
                raise ValueError("Enter a valid IPv4 or IPv6 address.") from None
    raise ValueError("Unsupported field type.")  # pragma: no cover - exhaustive enum


def validate_values(
    definitions: Iterable[FieldDefinition],
    raw_values: Mapping[str, Any],
    existing: Mapping[str, Any] | None = None,
    *,
    missing_booleans_false: bool = True,
) -> dict[str, Any]:
    """Validate raw input against active field definitions.

    Returns the normalized values for every definition that has one. Blank
    optional values are dropped; booleans default to False, because an
    unticked checkbox isn't posted at all. Pass ``missing_booleans_false=False``
    when ``raw_values`` lists only the fields being set (a bulk import): a
    boolean whose key is missing then gets no value instead. A choice value
    that is no longer offered is accepted only when it is unchanged from
    ``existing``, so retiring an option never silently erases stored data.
    Raises ``MetadataValidationError`` listing every invalid or missing field.
    """
    existing = existing or {}
    errors: dict[str, str] = {}
    values: dict[str, Any] = {}
    for definition in definitions:
        raw = raw_values.get(definition.key)
        text = "" if raw is None else str(raw).strip()
        if definition.field_type is FieldType.BOOLEAN:
            if raw is None and not missing_booleans_false:
                continue
            try:
                values[definition.key] = _coerce(definition, text)
            except ValueError as exc:
                errors[definition.key] = str(exc)
            continue
        if not text:
            if definition.required:
                errors[definition.key] = "This field is required."
            continue
        if (
            definition.field_type is FieldType.CHOICE
            and text not in definition.choices
            and text == existing.get(definition.key)
        ):
            values[definition.key] = text
            continue
        try:
            values[definition.key] = _coerce(definition, text)
        except ValueError as exc:
            errors[definition.key] = str(exc)
    if errors:
        raise MetadataValidationError(errors)
    return values


def merge_custom_fields(
    existing: Mapping[str, Any],
    validated: Mapping[str, Any],
    active_keys: Iterable[str],
) -> dict[str, Any]:
    """Combine new values for active fields with retained values for inactive ones.

    Values for deactivated fields are kept so history is not lost; values for
    active fields come only from ``validated`` (so clearing a field removes it).
    """
    active = set(active_keys)
    merged = {k: v for k, v in existing.items() if k not in active}
    merged.update(validated)
    return merged
