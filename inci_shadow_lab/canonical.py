"""Deterministic canonical JSON and domain-separated SHA-256 helpers."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from hashlib import sha256
import json
from collections.abc import Mapping


class CanonicalError(ValueError):
    """Raised when a value cannot be represented without ambiguity."""


def _decimal_text(value: Decimal) -> str:
    if not value.is_finite():
        raise CanonicalError("decimal_not_finite")
    if value == 0:
        return "0"
    decimal_tuple = value.as_tuple()
    coefficient = "".join(str(digit) for digit in decimal_tuple.digits)
    exponent = decimal_tuple.exponent
    if exponent >= 0:
        text = coefficient + ("0" * exponent)
    else:
        point = len(coefficient) + exponent
        if point <= 0:
            text = "0." + ("0" * -point) + coefficient
        else:
            text = coefficient[:point] + "." + coefficient[point:]
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return ("-" if decimal_tuple.sign else "") + text


def to_primitive(value: object) -> object:
    """Convert immutable contract values into the canonical JSON subset."""
    if value is None or isinstance(value, (str, bool)):
        return value
    if type(value) is int:
        return value
    if isinstance(value, float):
        raise CanonicalError("float_not_permitted")
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, Enum):
        return to_primitive(value.value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None or value.utcoffset().total_seconds() != 0:
            raise CanonicalError("datetime_not_utc")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: to_primitive(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        output: dict[str, object] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise CanonicalError("object_key_not_string")
            output[key] = to_primitive(item)
        return output
    if type(value) is tuple or type(value) is list:
        return [to_primitive(item) for item in value]
    raise CanonicalError("canonical_value_unsupported")


def canonical_json(value: object) -> str:
    """Return a single sorted UTF-8-safe JSON representation for a value."""
    return json.dumps(
        to_primitive(value), ensure_ascii=True, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    )


def canonical_json_bytes(value: object) -> bytes:
    return canonical_json(value).encode("ascii")


def digest(domain: str, value: object) -> str:
    """Hash canonical bytes with an explicit protocol/domain boundary."""
    if type(domain) is not str or not domain:
        raise CanonicalError("digest_domain_invalid")
    return sha256(b"inci-shadow-lab/v1/" + domain.encode("ascii") + b"\0" + canonical_json_bytes(value)).hexdigest()


def record_id(domain: str, value: object) -> str:
    """Return a deterministic, domain-namespaced record identifier."""
    if type(domain) is not str or not domain or any(not (char.islower() or char.isdigit() or char in "_-") for char in domain):
        raise CanonicalError("record_id_domain_invalid")
    return f"{domain}-{digest(domain, value)}"
