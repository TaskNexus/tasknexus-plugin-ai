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
OPTION_SCOPES = ("agent", "runtime")
PRESET_EXECUTION_MODES = ("read_only", "workspace_edit", "auto")
PRESET_REASONING_EFFORTS = ("low", "medium", "high", "max")
PRESET_ALLOWED_VALUES: dict[str, tuple[str, ...]] = {
    "execution_mode": PRESET_EXECUTION_MODES,
    "reasoning_effort": PRESET_REASONING_EFFORTS,
}


def _normalize_option_fields(raw_fields: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if not isinstance(raw_fields, list):
        return normalized
    for field in raw_fields:
        if not isinstance(field, dict) or not field.get("key"):
            continue
        entry = dict(field)
        scope = str(entry.get("scope") or "runtime").strip()
        entry["scope"] = scope if scope in OPTION_SCOPES else "runtime"
        normalized.append(entry)
    return normalized


def _normalize_supported_presets(raw_presets: Any) -> dict[str, list[str]]:
    if not isinstance(raw_presets, dict):
        return {}
    result: dict[str, list[str]] = {}
    for preset_key, allowed in PRESET_ALLOWED_VALUES.items():
        raw_values = raw_presets.get(preset_key)
        if not isinstance(raw_values, (list, tuple)):
            continue
        values = [str(item).strip() for item in raw_values if str(item).strip() in allowed]
        if values:
            result[preset_key] = list(dict.fromkeys(values))
    return result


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
    metadata["option_fields"] = _normalize_option_fields(metadata.get("option_fields"))
    metadata["supported_presets"] = _normalize_supported_presets(metadata.get("supported_presets"))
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


def split_option_fields(metadata: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    agent_fields: list[dict[str, Any]] = []
    runtime_fields: list[dict[str, Any]] = []
    for field in (metadata or {}).get("option_fields") or []:
        if not isinstance(field, dict) or not field.get("key"):
            continue
        if field.get("scope") == "agent":
            agent_fields.append(field)
        else:
            runtime_fields.append(field)
    return agent_fields, runtime_fields


def resolve_presets_for_provider(
    provider: Any,
    metadata: dict[str, Any] | None,
    *,
    execution_mode: str = "",
    reasoning_effort: str = "",
) -> tuple[dict[str, Any], list[str]]:
    requested: dict[str, str] = {}
    for key, raw_value in (("execution_mode", execution_mode), ("reasoning_effort", reasoning_effort)):
        value = str(raw_value or "").strip()
        if not value or value == "default":
            continue
        if value not in PRESET_ALLOWED_VALUES[key]:
            allowed_text = "、".join(PRESET_ALLOWED_VALUES[key])
            raise ValueError(f"{key} 必须是 default、{allowed_text} 之一。")
        requested[key] = value
    if not requested:
        return {}, []
    supported = (metadata or {}).get("supported_presets") or {}
    ignored: list[str] = []
    applicable: dict[str, str] = {}
    for key, value in requested.items():
        supported_values = supported.get(key) or []
        if value in supported_values:
            applicable[key] = value
        else:
            ignored.append(key)
    resolver = getattr(provider, "resolve_presets", None)
    if not applicable or not callable(resolver):
        return {}, list(requested.keys()) if not callable(resolver) else ignored
    raw_resolved = resolver(dict(applicable)) or {}
    if not isinstance(raw_resolved, dict):
        return {}, ignored
    _, runtime_fields = split_option_fields(metadata)
    runtime_keys = {field["key"] for field in runtime_fields}
    filtered = {key: value for key, value in raw_resolved.items() if key in runtime_keys}
    return filtered, ignored
