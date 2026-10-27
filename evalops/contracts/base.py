"""Shared contract primitives.

These are deliberately boring: canonical hashing, stable IDs, and strict
parsing. The contracts in the sibling modules are the interfaces the control
plane is built against; the measurement kernel keeps its own models until the
migration reaches it.
"""

from __future__ import annotations

import re
import uuid
from enum import Enum
from typing import Any, Mapping, Type, TypeVar

from evalops.core.hashing import hash_json

SCHEMA_VERSION = 1

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")

T = TypeVar("T", bound=Enum)


class ContractError(ValueError):
    """A contract was malformed, tampered with, or used in an invalid state."""


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def digest(payload: Mapping[str, Any]) -> str:
    return hash_json(dict(payload))


def content_id(prefix: str, payload: Mapping[str, Any]) -> str:
    return f"{prefix}_{digest(payload)[:12]}"


def is_hex64(value: str) -> bool:
    return bool(_HEX64.match(value))


def is_hex40(value: str) -> bool:
    return bool(_HEX40.match(value))


def normalize_digest(value: str) -> str:
    """Accept ``sha256:<hex>`` or plain hex; store plain hex."""
    if value.startswith("sha256:"):
        value = value[len("sha256:") :]
    if not is_hex64(value):
        raise ContractError(f"not a sha256 digest: {value!r}")
    return value


def check_schema(data: Mapping[str, Any], where: str) -> int:
    if "schema_version" not in data:
        raise ContractError(f"{where}: missing schema_version")
    version = data["schema_version"]
    if not isinstance(version, int) or isinstance(version, bool):
        raise ContractError(f"{where}: schema_version must be an integer")
    if version != SCHEMA_VERSION:
        raise ContractError(
            f"{where}: unsupported schema_version {version} (expected {SCHEMA_VERSION})"
        )
    return version


def reject_unknown(data: Mapping[str, Any], known: set[str], where: str) -> None:
    unknown = set(data) - known
    if unknown:
        raise ContractError(f"{where}: unknown fields: {sorted(unknown)}")


def require(data: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in data:
        raise ContractError(f"{where}: missing required field {key!r}")
    return data[key]


def req_str(data: Mapping[str, Any], key: str, where: str, *, allow_empty: bool = False) -> str:
    value = require(data, key, where)
    if not isinstance(value, str):
        raise ContractError(f"{where}.{key}: expected string")
    if not allow_empty and not value:
        raise ContractError(f"{where}.{key}: must not be empty")
    return value


def opt_str(data: Mapping[str, Any], key: str, default: str, where: str) -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ContractError(f"{where}.{key}: expected string")
    return value


def req_int(data: Mapping[str, Any], key: str, where: str) -> int:
    value = require(data, key, where)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ContractError(f"{where}.{key}: expected integer")
    return value


def opt_int(data: Mapping[str, Any], key: str, default: int, where: str) -> int:
    value = data.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ContractError(f"{where}.{key}: expected integer")
    return value


def req_number(data: Mapping[str, Any], key: str, where: str) -> float:
    value = require(data, key, where)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ContractError(f"{where}.{key}: expected number")
    return float(value)


def opt_number(data: Mapping[str, Any], key: str, default: float, where: str) -> float:
    value = data.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ContractError(f"{where}.{key}: expected number")
    return float(value)


def req_bool(data: Mapping[str, Any], key: str, where: str) -> bool:
    value = require(data, key, where)
    if not isinstance(value, bool):
        raise ContractError(f"{where}.{key}: expected boolean")
    return value


def opt_bool(data: Mapping[str, Any], key: str, default: bool, where: str) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ContractError(f"{where}.{key}: expected boolean")
    return value


def req_dict(data: Mapping[str, Any], key: str, where: str) -> dict[str, Any]:
    value = require(data, key, where)
    if not isinstance(value, dict):
        raise ContractError(f"{where}.{key}: expected object")
    return dict(value)


def opt_dict(data: Mapping[str, Any], key: str, where: str) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ContractError(f"{where}.{key}: expected object")
    return dict(value)


def req_list(data: Mapping[str, Any], key: str, where: str) -> list[Any]:
    value = require(data, key, where)
    if not isinstance(value, list):
        raise ContractError(f"{where}.{key}: expected array")
    return list(value)


def opt_list(data: Mapping[str, Any], key: str, where: str) -> list[Any]:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise ContractError(f"{where}.{key}: expected array")
    return list(value)


def as_enum(enum_cls: Type[T], value: Any, where: str) -> T:
    if isinstance(value, enum_cls):
        return value
    if not isinstance(value, str):
        raise ContractError(f"{where}: expected one of {[e.value for e in enum_cls]}")
    try:
        return enum_cls(value)
    except ValueError as exc:
        raise ContractError(
            f"{where}: invalid value {value!r}; expected one of {[e.value for e in enum_cls]}"
        ) from exc


def require_prefix(value: str, prefix: str, where: str) -> str:
    if not value.startswith(prefix + "_"):
        raise ContractError(f"{where}: expected an id starting with {prefix + '_'!r}")
    return value
