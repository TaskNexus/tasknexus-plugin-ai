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
    metadata["supports_native_session"] = bool(metadata.get("supports_native_session", False))
    metadata["supports_model_override"] = bool(metadata.get("supports_model_override", False))
    metadata["suggested_models"] = [str(item) for item in metadata.get("suggested_models") or []]
    metadata["secret_env_keys"] = [str(item) for item in metadata.get("secret_env_keys") or []]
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
