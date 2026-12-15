from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RelaySpec:
    protocol: str
    upstream_base_url: str
    upstream_headers: dict[str, str]
    base_url_env_key: str
    client_key_env_key: str
    clear_env_keys: tuple[str, ...]
    relay_path_suffix: str
    strip_auth_headers: tuple[str, ...]
    strip_query_keys: tuple[str, ...]


PROVIDER_RELAY_SPECS: dict[str, dict[str, Any]] = {
    "claude": {
        "protocol": "anthropic",
        "default_base_url": "https://api.anthropic.com",
        "base_url_env_key": "ANTHROPIC_BASE_URL",
        "client_key_env_key": "ANTHROPIC_API_KEY",
        "clear_env_keys": ("ANTHROPIC_AUTH_TOKEN",),
        "secret_key_priority": (
            ("ANTHROPIC_API_KEY", "x-api-key", ""),
            ("ANTHROPIC_AUTH_TOKEN", "Authorization", "Bearer "),
        ),
        "allow_keyless_custom_base_url": True,
        "relay_path_suffix": "",
        "strip_auth_headers": ("authorization", "x-api-key"),
        "strip_query_keys": (),
    },
    "codex": {
        "protocol": "openai",
        "default_base_url": "https://api.openai.com/v1",
        "base_url_env_key": "OPENAI_BASE_URL",
        "client_key_env_key": "OPENAI_API_KEY",
        "clear_env_keys": ("CODEX_API_KEY",),
        "secret_key_priority": (
            ("OPENAI_API_KEY", "Authorization", "Bearer "),
            ("CODEX_API_KEY", "Authorization", "Bearer "),
        ),
        "allow_keyless_custom_base_url": True,
        "relay_path_suffix": "/v1",
        "strip_auth_headers": ("authorization", "x-api-key"),
        "strip_query_keys": (),
    },
    "gemini": {
        "protocol": "gemini",
        "default_base_url": "https://generativelanguage.googleapis.com",
        "base_url_env_key": "GOOGLE_GEMINI_BASE_URL",
        "client_key_env_key": "GEMINI_API_KEY",
        "clear_env_keys": ("GOOGLE_API_KEY",),
        "secret_key_priority": (
            ("GEMINI_API_KEY", "x-goog-api-key", ""),
            ("GOOGLE_API_KEY", "x-goog-api-key", ""),
        ),
        "allow_keyless_custom_base_url": True,
        "relay_path_suffix": "",
        "strip_auth_headers": ("authorization", "x-goog-api-key", "x-api-key"),
        "strip_query_keys": ("key",),
    },
    "deepseek": {
        "protocol": "openai",
        "default_base_url": "https://api.deepseek.com",
        "base_url_env_key": "DEEPSEEK_BASE_URL",
        "client_key_env_key": "DEEPSEEK_API_KEY",
        "clear_env_keys": (),
        "secret_key_priority": (
            ("DEEPSEEK_API_KEY", "Authorization", "Bearer "),
        ),
        "allow_keyless_custom_base_url": True,
        "relay_path_suffix": "",
        "strip_auth_headers": ("authorization", "x-api-key"),
        "strip_query_keys": (),
    },
    "codebuddy": {
        "protocol": "openai",
        "default_base_url": "https://api.codebuddy.ai",
        "base_url_env_key": "CODEBUDDY_BASE_URL",
        "client_key_env_key": "CODEBUDDY_API_KEY",
        "clear_env_keys": ("CODEBUDDY_AUTH_TOKEN",),
        "secret_key_priority": (
            ("CODEBUDDY_API_KEY", "Authorization", "Bearer "),
            ("CODEBUDDY_AUTH_TOKEN", "Authorization", "Bearer "),
        ),
        "allow_keyless_custom_base_url": True,
        "relay_path_suffix": "",
        "strip_auth_headers": ("authorization", "x-api-key"),
        "strip_query_keys": (),
    },
    "antigravity": {
        "protocol": "gemini",
        "default_base_url": "https://generativelanguage.googleapis.com",
        "base_url_env_key": "GOOGLE_GEMINI_BASE_URL",
        "client_key_env_key": "GEMINI_API_KEY",
        "clear_env_keys": (),
        "secret_key_priority": (
            ("GEMINI_API_KEY", "x-goog-api-key", ""),
        ),
        "allow_keyless_custom_base_url": False,
        "relay_path_suffix": "",
        "strip_auth_headers": ("authorization", "x-goog-api-key", "x-api-key"),
        "strip_query_keys": ("key",),
    },
}


def describe_provider_relay(
    provider_key: str,
    configured_env_keys: set[str],
    provider: Any = None,
) -> dict[str, Any]:
    spec_def = PROVIDER_RELAY_SPECS.get(str(provider_key or "").strip())
    if spec_def is None:
        custom_fn = getattr(provider, "get_relay_spec", None)
        if not callable(custom_fn):
            return {
                "relay_supported": False,
                "relay_protocol": "",
                "relay_base_url_env_key": "",
                "relay_key_env_key": "",
            }
        return {
            "relay_supported": True,
            "relay_protocol": "openai",
            "relay_base_url_env_key": "",
            "relay_key_env_key": "",
        }
    has_secret = any(key in configured_env_keys for key, _, _ in spec_def["secret_key_priority"])
    has_custom_url = spec_def["base_url_env_key"] in configured_env_keys
    supported = has_secret or (bool(spec_def["allow_keyless_custom_base_url"]) and has_custom_url)
    return {
        "relay_supported": supported,
        "relay_protocol": spec_def["protocol"],
        "relay_base_url_env_key": spec_def["base_url_env_key"],
        "relay_key_env_key": spec_def["client_key_env_key"],
    }


def resolve_relay_spec(agent) -> RelaySpec:
    env = agent.env if isinstance(agent.env, dict) else {}
    custom_fn = getattr(agent.provider, "get_relay_spec", None)
    if callable(custom_fn):
        custom = custom_fn(dict(env))
        if isinstance(custom, dict) and custom.get("upstream_base_url"):
            return RelaySpec(
                protocol=str(custom.get("protocol") or "openai"),
                upstream_base_url=str(custom["upstream_base_url"]).strip().rstrip("/"),
                upstream_headers={str(k): str(v) for k, v in (custom.get("upstream_headers") or {}).items()},
                base_url_env_key=str(custom.get("base_url_env_key") or ""),
                client_key_env_key=str(custom.get("client_key_env_key") or ""),
                clear_env_keys=tuple(custom.get("clear_env_keys") or ()),
                relay_path_suffix=str(custom.get("relay_path_suffix") or ""),
                strip_auth_headers=tuple(custom.get("strip_auth_headers") or ("authorization", "x-api-key")),
                strip_query_keys=tuple(custom.get("strip_query_keys") or ()),
            )

    spec_def = PROVIDER_RELAY_SPECS.get(agent.provider_key)
    if spec_def is None:
        raise ValueError(f"Agent {agent.name}（{agent.provider_key}）暂不支持通过 AI 中转站网关转发。")

    custom_base_url = str(env.get(spec_def["base_url_env_key"]) or "").strip().rstrip("/")
    upstream_headers: dict[str, str] = {}
    has_secret = False
    for env_key, header_name, prefix in spec_def["secret_key_priority"]:
        secret_value = str(env.get(env_key) or "").strip()
        if secret_value:
            upstream_headers[header_name] = f"{prefix}{secret_value}"
            has_secret = True
            break

    if not has_secret and not (spec_def["allow_keyless_custom_base_url"] and custom_base_url):
        raise ValueError(
            f"Agent {agent.name} 未配置服务端 API Key 或自定义 Base URL，无法启用 AI 中转站转发。"
        )

    upstream_base_url = custom_base_url or spec_def["default_base_url"].rstrip("/")
    return RelaySpec(
        protocol=spec_def["protocol"],
        upstream_base_url=upstream_base_url,
        upstream_headers=upstream_headers,
        base_url_env_key=spec_def["base_url_env_key"],
        client_key_env_key=spec_def["client_key_env_key"],
        clear_env_keys=tuple(spec_def["clear_env_keys"]),
        relay_path_suffix=spec_def["relay_path_suffix"],
        strip_auth_headers=tuple(spec_def["strip_auth_headers"]),
        strip_query_keys=tuple(spec_def["strip_query_keys"]),
    )


def build_relay_client_url(site_url: str, project_id: int, agent_id: str, spec: RelaySpec) -> str:
    base = str(site_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("未配置平台对外站点地址（site_url），无法生成 AI 中转站地址。")
    return f"{base}/api/stream/ai/relay/projects/{int(project_id)}/{agent_id}{spec.relay_path_suffix}"


def build_relay_child_env(
    base_env: dict[str, str],
    agent,
    spec: RelaySpec,
    *,
    relay_url: str,
    virtual_key: str,
) -> dict[str, str]:
    strip_keys = set(agent.metadata.get("secret_env_keys") or [])
    strip_keys.update(spec.clear_env_keys)
    strip_keys.add(spec.base_url_env_key)
    strip_keys.add(spec.client_key_env_key)
    result = {
        str(key): str(value)
        for key, value in base_env.items()
        if str(key) not in strip_keys
    }
    if spec.base_url_env_key:
        result[spec.base_url_env_key] = relay_url
    if spec.client_key_env_key:
        result[spec.client_key_env_key] = virtual_key
    if agent.provider_key == "claude":
        result.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        result.setdefault("DISABLE_AUTOUPDATER", "1")
    elif agent.provider_key == "codex" and virtual_key:
        result["CODEX_API_KEY"] = virtual_key
    return result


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
    opts = options if isinstance(options, dict) else {}
    fields = (metadata or {}).get("option_fields") or []
    for field in fields:
        if not isinstance(field, dict):
            continue
        key = str(field.get("key") or "")
        if not key or key not in opts:
            continue
        value = opts.get(key)
        if field.get("dangerous") and bool(value):
            return f"{key}={value}"
        dangerous_values = field.get("dangerous_values") or []
        if value in dangerous_values:
            return f"{key}={value}"
    for key, value in opts.items():
        if key in DANGEROUS_OPTION_BOOL_KEYS and bool(value):
            return f"{key}={value}"
        if isinstance(value, str) and value in DANGEROUS_OPTION_VALUES:
            return f"{key}={value}"
    return ""
