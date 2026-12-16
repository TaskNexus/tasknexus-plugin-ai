from __future__ import annotations

from typing import Any

DANGEROUS_OPTION_BOOL_KEYS = frozenset({"full_auto", "skip_permissions", "force", "trust_all_tools"})
DANGEROUS_OPTION_VALUES = frozenset({"bypassPermissions", "danger-full-access", "yolo"})


def find_dangerous_workspace_mode_reason(
    metadata: dict[str, Any] | None,
    *,
    execution_mode: str = "",
    options: dict[str, Any] | None = None,
) -> str:
    if str(execution_mode or "").strip() == "auto":
        return "execution_mode=auto"
    option_map = options or {}
    for field in (metadata or {}).get("option_fields") or []:
        key = str(field.get("key") or "")
        if not key or key not in option_map:
            continue
        value = option_map.get(key)
        if field.get("dangerous") and bool(value):
            return f"{key}={value}"
        if value in (field.get("dangerous_values") or []):
            return f"{key}={value}"
    for key, value in option_map.items():
        if key in DANGEROUS_OPTION_BOOL_KEYS and bool(value):
            return f"{key}={value}"
        if isinstance(value, str) and value in DANGEROUS_OPTION_VALUES:
            return f"{key}={value}"
    return ""
