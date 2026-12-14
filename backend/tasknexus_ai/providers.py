"""厂商插件发现：基于宿主 list_services('ai.provider.')。"""

from __future__ import annotations

import logging
from typing import Any

from plugin_system.sdk.services import list_services

logger = logging.getLogger("django")

PROVIDER_SERVICE_PREFIX = "ai.provider."


def list_providers() -> dict[str, Any]:
    providers: dict[str, Any] = {}
    for name, service in list_services(PROVIDER_SERVICE_PREFIX).items():
        key = name[len(PROVIDER_SERVICE_PREFIX):]
        if key and service is not None:
            providers[key] = service
    return providers


def get_provider(key: str) -> Any | None:
    if not key:
        return None
    return list_providers().get(key)


CREDENTIAL_FIELD_TYPES = ("secret", "url", "text", "select")


def _normalize_credential_fields(raw_fields: Any, legacy_secret_keys: list[str]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(raw_fields, list) and raw_fields:
        for item in raw_fields:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            field_type = str(item.get("type") or "secret").strip()
            if field_type not in CREDENTIAL_FIELD_TYPES:
                field_type = "text"
            entry: dict[str, Any] = {
                "key": key,
                "label": str(item.get("label") or key),
                "type": field_type,
                "placeholder": str(item.get("placeholder") or ""),
                "description": str(item.get("description") or ""),
            }
            if field_type == "select":
                entry["choices"] = [
                    {
                        "value": str(choice.get("value", "")),
                        "label": str(choice.get("label") or choice.get("value") or ""),
                    }
                    for choice in (item.get("choices") or [])
                    if isinstance(choice, dict)
                ]
                entry["default"] = str(item.get("default") or "")
            normalized.append(entry)
        return normalized
    for key in legacy_secret_keys:
        clean_key = str(key or "").strip()
        if not clean_key or clean_key in seen:
            continue
        seen.add(clean_key)
        normalized.append(
            {
                "key": clean_key,
                "label": clean_key,
                "type": "secret",
                "placeholder": "",
                "description": "",
            }
        )
    return normalized


def get_provider_metadata(provider: Any, key: str = "") -> dict[str, Any]:
    try:
        raw = provider.get_metadata() or {}
    except Exception:
        logger.exception("AI provider %s get_metadata failed", key)
        raw = {}
    metadata = dict(raw) if isinstance(raw, dict) else {}
    metadata.setdefault("provider", key)
    metadata.setdefault("display_name", key)
    metadata.setdefault("icon", "")
    metadata.setdefault("default_executable", key)
    metadata["default_runner"] = str(metadata.get("default_runner") or "").strip()
    metadata["supports_native_session"] = bool(metadata.get("supports_native_session", False))
    metadata["supports_model_override"] = bool(metadata.get("supports_model_override", False))
    metadata["supports_dynamic_mcp"] = bool(metadata.get("supports_dynamic_mcp", False))
    metadata["supports_dynamic_models"] = bool(
        metadata["supports_model_override"]
        and (
            callable(getattr(provider, "build_list_models_command", None))
            or callable(getattr(provider, "list_models", None))
        )
    )
    metadata["suggested_models"] = [str(item) for item in metadata.get("suggested_models") or []]
    legacy_secret_keys = [str(item) for item in metadata.get("secret_env_keys") or []]
    credential_fields = _normalize_credential_fields(metadata.get("credential_fields"), legacy_secret_keys)
    metadata["credential_fields"] = credential_fields
    metadata["secret_env_keys"] = [field["key"] for field in credential_fields if field["type"] == "secret"]
    option_fields = metadata.get("option_fields") or []
    metadata["option_fields"] = [field for field in option_fields if isinstance(field, dict) and field.get("key")]
    return metadata


def list_provider_metadata() -> list[dict[str, Any]]:
    result = []
    for key, provider in sorted(list_providers().items()):
        item = get_provider_metadata(provider, key)
        item["enabled"] = True
        result.append(item)
    return result


def is_dangerous_option(field: dict[str, Any], value: Any) -> bool:
    if value is None:
        return False
    dangerous_values = field.get("dangerous_values") or []
    if dangerous_values and value in dangerous_values:
        return True
    if field.get("dangerous"):
        return value != field.get("default")
    return False
