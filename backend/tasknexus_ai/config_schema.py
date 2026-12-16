from __future__ import annotations

import copy
from dataclasses import dataclass, field
import re
from typing import Any
from urllib.parse import urlparse

from plugin_system.base import PluginGlobalConfigHandler, ProjectPluginConfigHandler

from .providers import get_provider, get_provider_metadata, resolve_presets_for_provider, split_option_fields

PLUGIN_ID = "ai"
SECRET_MASK = "***"
SECRET_KEEP_SENTINEL = "__TN_SECRET_KEEP__"

DEFAULT_EXECUTION = {
    "node_version": "",
    "default_timeout_seconds": 1800,
    "max_timeout_seconds": 7200,
    "max_concurrency": 4,
    "max_runs_per_user": 2,
    "max_automation_concurrency": 8,
}

AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
MCP_SERVER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
BLOCKED_MCP_HOSTS = frozenset({"169.254.169.254", "metadata.google.internal", "metadata"})
ENV_KEY_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]*$")
EXECUTABLE_PATTERN = re.compile(r"^[A-Za-z0-9_./+-]+$")
URL_VALUE_PATTERN = re.compile(r"^https?://[^\s'\"`]+$")
FORBIDDEN_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TMP",
        "TEMP",
        "NODE_OPTIONS",
        "NODE_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "BASH_ENV",
        "ENV",
        "PROMPT_COMMAND",
        "IFS",
        "GIT_SSH_COMMAND",
        "_TN_LANDLOCK_CONFIG",
    }
)
FORBIDDEN_ENV_PREFIXES = ("LD_", "DYLD_")
PROJECT_TOP_LEVEL_KEYS = frozenset(
    {
        "inherit_global_agents",
        "bound_agent_ids",
        "default_agent_id",
        "execution_agent_ids",
        "agent_overrides",
        "allow_workspace_dangerous_mode",
    }
)
PROJECT_READONLY_KEYS = frozenset({"workspace_root", "max_timeout_seconds"})
PROJECT_OVERRIDE_KEYS = frozenset({"default_model", "timeout_seconds", "default_options"})
PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS = frozenset(
    {"working_dir", "knowledge_dataset_ids", "knowledge_retrieval_mode", "credentials", "secret_env"}
)


class AgentConfigError(ValueError):
    pass


def _as_int(value: Any, name: str, *, minimum: int, maximum: int, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise AgentConfigError(f"{name} 必须是整数。")
    if number < minimum or number > maximum:
        raise AgentConfigError(f"{name} 必须在 {minimum} 到 {maximum} 之间。")
    return number


def _as_str(value: Any) -> str:
    return str(value or "").strip()


def _as_str_list(value: Any, name: str) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise AgentConfigError(f"{name} 必须是字符串列表。")
    result = []
    for item in value:
        if not isinstance(item, (str, int, float)):
            raise AgentConfigError(f"{name} 必须是字符串列表。")
        text = str(item)
        if "\x00" in text:
            raise AgentConfigError(f"{name} 不能包含空字符。")
        result.append(text)
    return result


def validate_env_key(key: str, name: str = "env") -> str:
    cleaned = _as_str(key)
    if not ENV_KEY_PATTERN.match(cleaned):
        raise AgentConfigError(f"{name} 的键 {cleaned!r} 只能包含大写字母、数字和下划线，且不能以数字开头。")
    if cleaned in FORBIDDEN_ENV_KEYS or cleaned.startswith(FORBIDDEN_ENV_PREFIXES):
        raise AgentConfigError(f"{name} 不允许设置 {cleaned}。")
    return cleaned


def validate_model_name(value: Any, name: str = "model") -> str:
    text = _as_str(value)
    if not text:
        return ""
    if len(text) > 255 or text.startswith("-") or any(ch in text for ch in ("\r", "\n", "\x00")):
        raise AgentConfigError(f"{name} 不合法（不能以 '-' 开头，不能包含控制字符，长度不超过 255）。")
    return text


def validate_mcp_servers(raw: Any) -> list[dict[str, Any]]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise AgentConfigError("mcp_servers 必须是列表。")
    if len(raw) > 8:
        raise AgentConfigError("单次运行最多挂载 8 个动态 MCP 服务。")
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise AgentConfigError(f"mcp_servers[{index}] 必须是对象。")
        name = _as_str(item.get("name"))
        if not MCP_SERVER_NAME_PATTERN.match(name):
            raise AgentConfigError(f"mcp_servers[{index}].name 不合法（仅支持字母、数字、- 和 _，长度 1-64）。")
        if name in seen:
            raise AgentConfigError(f"mcp_servers 名称重复：{name}。")
        seen.add(name)
        transport = _as_str(item.get("transport")) or "http"
        if transport != "http":
            raise AgentConfigError(f"mcp_servers[{name}] 仅支持 http 传输模式。")
        url = _as_str(item.get("url"))
        if not URL_VALUE_PATTERN.match(url):
            raise AgentConfigError(f"mcp_servers[{name}].url 必须是合法的 http(s) 地址。")
        host = (urlparse(url).hostname or "").strip().lower()
        if not host or host in BLOCKED_MCP_HOSTS:
            raise AgentConfigError(f"mcp_servers[{name}].url 目标主机不被允许。")
        raw_headers = item.get("headers") or {}
        if not isinstance(raw_headers, dict):
            raise AgentConfigError(f"mcp_servers[{name}].headers 必须是对象。")
        headers: dict[str, str] = {}
        for header_key, header_value in raw_headers.items():
            clean_key = _as_str(header_key)
            clean_value = str(header_value or "")
            if not clean_key or any(ch in clean_key for ch in ("\r", "\n", "\x00", ":")):
                raise AgentConfigError(f"mcp_servers[{name}].headers 键名不合法。")
            if any(ch in clean_value for ch in ("\r", "\n", "\x00")):
                raise AgentConfigError(f"mcp_servers[{name}].headers[{clean_key}] 不能包含控制字符。")
            headers[clean_key] = clean_value
        result.append({"name": name, "transport": transport, "url": url, "headers": headers})
    return result


def validate_credentials(
    raw: Any,
    *,
    provider_metadata: dict[str, Any] | None,
    name: str = "credentials",
) -> dict[str, str]:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise AgentConfigError(f"{name} 必须是对象。")
    non_secret_fields = (
        {
            field_def["key"]: field_def
            for field_def in (provider_metadata.get("credential_fields") or [])
            if field_def.get("key") and field_def.get("type") != "secret"
        }
        if provider_metadata is not None
        else None
    )
    result: dict[str, str] = {}
    for raw_key, raw_value in raw.items():
        key = validate_env_key(raw_key, name)
        text = _as_str(raw_value)
        if not text:
            continue
        if any(ch in text for ch in ("\x00", "\r", "\n")):
            raise AgentConfigError(f"{name}.{key} 不能包含控制字符。")
        if non_secret_fields is not None:
            field_def = non_secret_fields.get(key)
            if field_def is None:
                allowed_list = ", ".join(non_secret_fields.keys()) or "无"
                raise AgentConfigError(f"{name} 不允许设置 {key}（厂商只声明了 {allowed_list}）。")
            field_type = field_def.get("type")
            if field_type == "url" and not URL_VALUE_PATTERN.match(text):
                raise AgentConfigError(f"{name}.{key} 必须是合法的 http(s) 地址。")
            if field_type == "select":
                choices = [choice.get("value") for choice in field_def.get("choices") or []]
                if text not in choices:
                    raise AgentConfigError(f"{name}.{key} 必须是 {', '.join(map(str, choices))} 之一。")
        result[key] = text
    return result


def normalize_execution(raw: Any) -> dict[str, Any]:
    raw_map = raw if isinstance(raw, dict) else {}
    node_version = _as_str(raw_map.get("node_version"))
    if node_version and not VERSION_PATTERN.match(node_version):
        raise AgentConfigError("execution.node_version 版本号格式无效。")
    max_timeout = _as_int(
        raw_map.get("max_timeout_seconds"),
        "execution.max_timeout_seconds",
        minimum=60,
        maximum=86400,
        default=DEFAULT_EXECUTION["max_timeout_seconds"],
    )
    default_timeout = _as_int(
        raw_map.get("default_timeout_seconds"),
        "execution.default_timeout_seconds",
        minimum=30,
        maximum=max_timeout,
        default=min(DEFAULT_EXECUTION["default_timeout_seconds"], max_timeout),
    )
    return {
        "node_version": node_version,
        "default_timeout_seconds": default_timeout,
        "max_timeout_seconds": max_timeout,
        "max_concurrency": _as_int(
            raw_map.get("max_concurrency"),
            "execution.max_concurrency",
            minimum=1,
            maximum=256,
            default=DEFAULT_EXECUTION["max_concurrency"],
        ),
        "max_runs_per_user": _as_int(
            raw_map.get("max_runs_per_user"),
            "execution.max_runs_per_user",
            minimum=1,
            maximum=256,
            default=DEFAULT_EXECUTION["max_runs_per_user"],
        ),
        "max_automation_concurrency": _as_int(
            raw_map.get("max_automation_concurrency"),
            "execution.max_automation_concurrency",
            minimum=1,
            maximum=256,
            default=DEFAULT_EXECUTION["max_automation_concurrency"],
        ),
    }


def _validate_options(
    raw: Any,
    provider_metadata: dict[str, Any] | None,
    name: str,
    *,
    allowed_scopes: tuple[str, ...] = ("agent", "runtime"),
) -> dict[str, Any]:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise AgentConfigError(f"{name} 必须是对象。")
    fields = {item["key"]: item for item in (provider_metadata or {}).get("option_fields", [])}
    result: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(value, (str, int, float, bool)) and value is not None:
            raise AgentConfigError(f"{name}.{key} 只能是字符串、数字或布尔值。")
        if provider_metadata is None:
            result[str(key)] = value
            continue
        field_def = fields.get(key)
        if field_def is None:
            raise AgentConfigError(f"{name} 包含未知选项 {key}。")
        scope = str(field_def.get("scope") or "runtime")
        if scope not in allowed_scopes:
            raise AgentConfigError(f"{name}.{key} 为通道级配置，仅可在全局配置中修改。")
        field_type = field_def.get("type", "string")
        if field_type == "bool":
            value = bool(value)
        elif field_type == "select":
            choices = [choice.get("value") for choice in field_def.get("choices") or []]
            if value not in choices:
                raise AgentConfigError(f"{name}.{key} 必须是 {', '.join(map(str, choices))} 之一。")
        else:
            value = "" if value is None else str(value)
        result[key] = value
    return result


def validate_runtime_options(
    raw: Any,
    provider_metadata: dict[str, Any] | None,
    name: str = "options",
) -> dict[str, Any]:
    return _validate_options(raw, provider_metadata, name, allowed_scopes=("runtime",))


def normalize_agent(
    raw: Any,
    index: int,
    *,
    max_timeout: int,
) -> dict[str, Any]:
    name_prefix = f"agents[{index}]"
    if not isinstance(raw, dict):
        raise AgentConfigError(f"{name_prefix} 必须是对象。")
    agent_id = _as_str(raw.get("id"))
    if not AGENT_ID_PATTERN.match(agent_id):
        raise AgentConfigError(f"{name_prefix}.id 只能包含小写字母、数字、- 和 _，长度 1-64。")
    provider_key = _as_str(raw.get("provider"))
    if not provider_key:
        raise AgentConfigError(f"{name_prefix}.provider 不能为空。")
    provider = get_provider(provider_key)
    metadata = get_provider_metadata(provider, provider_key) if provider is not None else None

    executable = _as_str(raw.get("executable"))
    if executable and not EXECUTABLE_PATTERN.match(executable):
        raise AgentConfigError(f"{name_prefix}.executable 只能是命令名或绝对路径。")
    env_raw = raw.get("env") or {}
    if not isinstance(env_raw, dict):
        raise AgentConfigError(f"{name_prefix}.env 必须是对象。")
    env = {validate_env_key(key, f"{name_prefix}.env"): str(value) for key, value in env_raw.items()}
    timeout_seconds = _as_int(
        raw.get("timeout_seconds"),
        f"{name_prefix}.timeout_seconds",
        minimum=0,
        maximum=max_timeout,
        default=0,
    )
    available_models = [
        validate_model_name(item, f"{name_prefix}.available_models")
        for item in _as_str_list(raw.get("available_models"), f"{name_prefix}.available_models")
        if item.strip()
    ]
    default_model = validate_model_name(raw.get("default_model"), f"{name_prefix}.default_model")
    if metadata is not None and not metadata.get("supports_model_override"):
        available_models = []
        default_model = ""
    agent = {
        "id": agent_id,
        "name": _as_str(raw.get("name")) or agent_id,
        "provider": provider_key,
        "enabled": bool(raw.get("enabled", True)),
        "executable": executable,
        "default_model": default_model,
        "available_models": available_models,
        "timeout_seconds": timeout_seconds,
        "extra_args": _as_str_list(raw.get("extra_args"), f"{name_prefix}.extra_args"),
        "env": env,
        "options": _validate_options(raw.get("options"), metadata, f"{name_prefix}.options"),
    }
    if agent["available_models"] and agent["default_model"] and agent["default_model"] not in agent["available_models"]:
        raise AgentConfigError(f"{name_prefix}.default_model 必须在 available_models 内。")
    return agent


def normalize_global_config(raw: Any, existing_secrets: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    raw_map = raw if isinstance(raw, dict) else {}
    execution = normalize_execution(raw_map.get("execution"))
    raw_agents = raw_map.get("agents") or []
    if not isinstance(raw_agents, list):
        raise AgentConfigError("agents 必须是列表。")
    agents = []
    seen: set[str] = set()
    for index, raw_agent in enumerate(raw_agents):
        agent = normalize_agent(raw_agent, index, max_timeout=execution["max_timeout_seconds"])
        if agent["id"] in seen:
            raise AgentConfigError(f"Agent ID {agent['id']} 重复。")
        seen.add(agent["id"])
        agents.append(agent)
    return {"execution": execution, "agents": agents}, {}


def serialize_global_config(config: dict[str, Any], secrets: dict[str, Any] | None = None) -> dict[str, Any]:
    config_map = config if isinstance(config, dict) else {}
    try:
        execution = normalize_execution(config_map.get("execution"))
    except AgentConfigError:
        execution = dict(DEFAULT_EXECUTION)
    agents = []
    for agent in config_map.get("agents") or []:
        if not isinstance(agent, dict):
            continue
        item = copy.deepcopy(agent)
        for legacy_key in ("working_dir", "home_dir", "runner", "credentials", "secret_env"):
            item.pop(legacy_key, None)
        agents.append(item)
    return {"execution": execution, "agents": agents}


class AiGlobalConfigHandler(PluginGlobalConfigHandler):
    plugin_id = PLUGIN_ID

    def get_default_config(self) -> dict:
        return {"execution": dict(DEFAULT_EXECUTION), "agents": []}

    def serialize_config(self, config: dict) -> dict:
        return serialize_global_config(config, {})

    def serialize_with_secrets(self, config: dict, secrets: dict) -> dict:
        return serialize_global_config(config, {})

    def validate_config(self, config: object) -> dict:
        normalized, _ = normalize_global_config(config, {})
        return normalized

    def validate_and_split(self, raw_config: object, existing_config: dict, existing_secrets: dict) -> tuple[dict, dict]:
        return normalize_global_config(raw_config, {})

    def after_save(self, config: dict) -> None:
        from plugin_system.sdk.services import get_service

        modules = get_service("client_agent.modules")
        if modules is None:
            return
        for agent in modules.list_agents(feature="ai"):
            if agent.get("status") == "ONLINE":
                modules.trigger_sync(agent["id"])


def load_global_record() -> tuple[dict[str, Any], dict[str, Any]]:
    from plugin_system.models import PluginGlobalConfig

    record = PluginGlobalConfig.objects.filter(plugin_id=PLUGIN_ID).first()
    if record is None:
        return {"execution": dict(DEFAULT_EXECUTION), "agents": []}, {}
    return (record.config if isinstance(record.config, dict) else {}), {}


def get_execution_config(*, include_secrets: bool = False) -> dict[str, Any]:
    config, _ = load_global_record()
    try:
        return normalize_execution(config.get("execution"))
    except AgentConfigError:
        return dict(DEFAULT_EXECUTION)


def list_global_agents() -> list[dict[str, Any]]:
    config, _ = load_global_record()
    return [copy.deepcopy(agent) for agent in config.get("agents") or [] if isinstance(agent, dict) and agent.get("id")]


def _normalize_execution_agent_ids(raw: Any) -> list[int]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise AgentConfigError("execution_agent_ids 必须是整数列表。")
    result: list[int] = []
    for item in raw:
        try:
            agent_id = int(item)
        except (TypeError, ValueError):
            raise AgentConfigError("execution_agent_ids 的元素必须是正整数。")
        if agent_id <= 0:
            raise AgentConfigError("execution_agent_ids 的元素必须是正整数。")
        if agent_id not in result:
            result.append(agent_id)
    return result


def normalize_project_config(
    project_id: int,
    raw: Any,
    existing_secrets: dict[str, Any] | None = None,
    existing_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    if raw in (None, ""):
        raw = {}
    if not isinstance(raw, dict):
        raise AgentConfigError("项目 AI 配置必须是对象。")
    filtered_raw = {key: value for key, value in raw.items() if key not in PROJECT_READONLY_KEYS}
    unknown = sorted(set(filtered_raw) - PROJECT_TOP_LEVEL_KEYS)
    if unknown:
        raise AgentConfigError(f"项目级不允许设置 {', '.join(unknown)}。")

    execution = get_execution_config()
    global_agents = {agent["id"]: agent for agent in list_global_agents()}
    bound = []
    for agent_id in _as_str_list(filtered_raw.get("bound_agent_ids"), "bound_agent_ids"):
        if agent_id not in global_agents:
            raise AgentConfigError(f"Agent {agent_id} 不存在于全局配置。")
        if agent_id not in bound:
            bound.append(agent_id)
    default_agent_id = _as_str(filtered_raw.get("default_agent_id"))
    if default_agent_id and default_agent_id not in global_agents:
        raise AgentConfigError(f"默认 Agent {default_agent_id} 不存在于全局配置。")
    execution_agent_ids = _normalize_execution_agent_ids(filtered_raw.get("execution_agent_ids"))

    raw_overrides = filtered_raw.get("agent_overrides") or {}
    if not isinstance(raw_overrides, dict):
        raise AgentConfigError("agent_overrides 必须是对象。")
    overrides: dict[str, dict[str, Any]] = {}
    for agent_id, raw_override in raw_overrides.items():
        name = f"agent_overrides.{agent_id}"
        agent = global_agents.get(agent_id)
        if agent is None:
            raise AgentConfigError(f"Agent {agent_id} 不存在于全局配置。")
        if not isinstance(raw_override, dict):
            raise AgentConfigError(f"{name} 必须是对象。")
        cleaned_override = {
            key: value for key, value in raw_override.items() if key not in PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS
        }
        forbidden = sorted(set(cleaned_override) - PROJECT_OVERRIDE_KEYS)
        if forbidden:
            raise AgentConfigError(f"项目级不允许覆写 {', '.join(forbidden)}，这些只能在全局配置中设置。")
        override: dict[str, Any] = {}
        default_model = validate_model_name(cleaned_override.get("default_model"), f"{name}.default_model")
        if default_model:
            available = agent.get("available_models") or []
            if available and default_model not in available:
                raise AgentConfigError(f"{name}.default_model 必须在 {', '.join(available)} 内。")
            override["default_model"] = default_model
        timeout_seconds = _as_int(
            cleaned_override.get("timeout_seconds"),
            f"{name}.timeout_seconds",
            minimum=0,
            maximum=execution["max_timeout_seconds"],
            default=0,
        )
        if timeout_seconds:
            override["timeout_seconds"] = timeout_seconds
        provider = get_provider(agent.get("provider", ""))
        metadata = get_provider_metadata(provider, agent["provider"]) if provider is not None else None
        raw_default_options = cleaned_override.get("default_options")
        if raw_default_options not in (None, ""):
            default_options = validate_runtime_options(raw_default_options, metadata, f"{name}.default_options")
            if default_options:
                override["default_options"] = default_options
        if override:
            overrides[agent_id] = override
    config = {
        "inherit_global_agents": bool(filtered_raw.get("inherit_global_agents", True)),
        "bound_agent_ids": bound,
        "default_agent_id": default_agent_id,
        "execution_agent_ids": execution_agent_ids,
        "agent_overrides": overrides,
        "allow_workspace_dangerous_mode": bool(filtered_raw.get("allow_workspace_dangerous_mode", False)),
    }
    return config, {}


def serialize_project_config(config: dict[str, Any], secrets: dict[str, Any] | None = None) -> dict[str, Any]:
    config_map = config if isinstance(config, dict) else {}
    overrides = {}
    for agent_id, raw_override in (config_map.get("agent_overrides") or {}).items():
        if not isinstance(raw_override, dict):
            continue
        cleaned = {
            key: copy.deepcopy(value)
            for key, value in raw_override.items()
            if key not in PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS
        }
        if cleaned:
            overrides[agent_id] = cleaned
    execution = get_execution_config()
    try:
        execution_agent_ids = _normalize_execution_agent_ids(config_map.get("execution_agent_ids"))
    except AgentConfigError:
        execution_agent_ids = []
    return {
        "inherit_global_agents": bool(config_map.get("inherit_global_agents", True)),
        "bound_agent_ids": list(config_map.get("bound_agent_ids") or []),
        "default_agent_id": str(config_map.get("default_agent_id") or ""),
        "execution_agent_ids": execution_agent_ids,
        "agent_overrides": overrides,
        "allow_workspace_dangerous_mode": bool(config_map.get("allow_workspace_dangerous_mode", False)),
        "max_timeout_seconds": execution["max_timeout_seconds"],
    }


class AiProjectConfigHandler(ProjectPluginConfigHandler):
    plugin_id = PLUGIN_ID

    def get_default_config(self) -> dict[str, Any]:
        return {
            "inherit_global_agents": True,
            "bound_agent_ids": [],
            "default_agent_id": "",
            "execution_agent_ids": [],
            "agent_overrides": {},
            "allow_workspace_dangerous_mode": False,
        }

    def serialize_for_project(self, project: Any, config: dict[str, Any]) -> dict[str, Any]:
        return serialize_project_config(config, {})

    def serialize_for_project_with_secrets(self, project: Any, config: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
        return serialize_project_config(config, {})

    def validate_for_project(self, project: Any, config: object) -> dict[str, Any]:
        normalized, _ = normalize_project_config(project.id, config, {})
        return normalized

    def validate_for_project_and_split(
        self,
        project: Any,
        raw_config: object,
        existing_config: dict[str, Any],
        existing_secrets: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return normalize_project_config(project.id, raw_config, {}, {})


def load_project_record(project_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    from projects.models import ProjectPluginConfig

    record = ProjectPluginConfig.objects.filter(project_id=project_id, plugin_id=PLUGIN_ID).first()
    if record is None:
        return AiProjectConfigHandler().get_default_config(), {}
    return (record.config if isinstance(record.config, dict) else {}), {}


def get_project_execution_agent_ids(project_id: int) -> list[int]:
    config, _ = load_project_record(int(project_id))
    try:
        return _normalize_execution_agent_ids(config.get("execution_agent_ids"))
    except AgentConfigError:
        return []


def project_allows_workspace_dangerous_mode(project_id: int) -> bool:
    config, _ = load_project_record(int(project_id))
    return bool(config.get("allow_workspace_dangerous_mode", False))


@dataclass
class ResolvedAgent:
    id: str
    name: str
    provider_key: str
    provider: Any
    metadata: dict[str, Any]
    available: bool
    unavailable_reason: str
    executable: str
    default_model: str
    available_models: list[str]
    timeout_seconds: int
    extra_args: list[str]
    options: dict[str, Any]
    env: dict[str, str] = field(default_factory=dict, repr=False)

    def runtime_default_options(self) -> dict[str, Any]:
        _, runtime_fields = split_option_fields(self.metadata)
        runtime_keys = {item["key"] for item in runtime_fields}
        return {key: value for key, value in (self.options or {}).items() if key in runtime_keys}

    def resolve_runtime_options(
        self,
        *,
        execution_mode: str = "",
        reasoning_effort: str = "",
        options: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        effective = self.runtime_default_options()
        try:
            preset_options, ignored = resolve_presets_for_provider(
                self.provider,
                self.metadata,
                execution_mode=execution_mode,
                reasoning_effort=reasoning_effort,
            )
        except ValueError as exc:
            raise AgentConfigError(str(exc)) from exc
        if preset_options:
            effective.update(validate_runtime_options(preset_options, self.metadata, "presets"))
        if options not in (None, ""):
            effective.update(validate_runtime_options(options, self.metadata, "options"))
        return effective, ignored

    def to_public_dict(self) -> dict[str, Any]:
        _, runtime_fields = split_option_fields(self.metadata)
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider_key,
            "provider_display_name": self.metadata.get("display_name") or self.provider_key,
            "icon": self.metadata.get("icon") or "",
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "default_model": self.default_model,
            "available_models": list(self.available_models),
            "supports_native_session": bool(self.metadata.get("supports_native_session")),
            "supports_model_override": bool(self.metadata.get("supports_model_override")),
            "supports_dynamic_mcp": bool(self.metadata.get("supports_dynamic_mcp")),
            "supported_presets": copy.deepcopy(self.metadata.get("supported_presets") or {}),
            "runtime_option_fields": copy.deepcopy(runtime_fields),
            "default_options": self.runtime_default_options(),
        }

    def resolve_model(self, requested: str) -> str:
        cleaned = validate_model_name(requested, "model")
        if not cleaned:
            return self.default_model
        if not self.metadata.get("supports_model_override"):
            raise AgentConfigError(f"Agent {self.name} 不支持指定模型。")
        if self.available_models and cleaned not in self.available_models:
            raise AgentConfigError(f"模型 {cleaned} 不在 Agent {self.name} 允许的列表内。")
        return cleaned


def _resolve(
    agent: dict[str, Any],
    *,
    project_config: dict[str, Any],
    execution: dict[str, Any],
) -> ResolvedAgent:
    agent_id = agent["id"]
    provider_key = agent.get("provider", "")
    provider = get_provider(provider_key)
    metadata = get_provider_metadata(provider, provider_key) if provider is not None else {"display_name": provider_key}
    override = (project_config.get("agent_overrides") or {}).get(agent_id) or {}

    available, reason = True, ""
    if not agent.get("enabled", True):
        available, reason = False, "该 Agent 已在全局配置中停用。"
    elif provider is None:
        available, reason = False, f"厂商插件 {provider_key} 未安装或未启用。"

    timeout = override.get("timeout_seconds") or agent.get("timeout_seconds") or execution["default_timeout_seconds"]
    timeout = min(int(timeout), execution["max_timeout_seconds"])

    merged_options = dict(agent.get("options") or {})
    project_default_options = override.get("default_options")
    if isinstance(project_default_options, dict) and project_default_options:
        _, runtime_fields = split_option_fields(metadata)
        runtime_keys = {item["key"] for item in runtime_fields}
        for key, value in project_default_options.items():
            if not runtime_keys or key in runtime_keys:
                merged_options[key] = value

    supports_model_override = bool(metadata.get("supports_model_override"))
    return ResolvedAgent(
        id=agent_id,
        name=agent.get("name") or agent_id,
        provider_key=provider_key,
        provider=provider,
        metadata=metadata,
        available=available,
        unavailable_reason=reason,
        executable=agent.get("executable") or metadata.get("default_executable") or provider_key,
        default_model=(override.get("default_model") or agent.get("default_model") or "") if supports_model_override else "",
        available_models=list(agent.get("available_models") or []) if supports_model_override else [],
        timeout_seconds=timeout,
        extra_args=list(agent.get("extra_args") or []),
        options=merged_options,
        env=dict(agent.get("env") or {}),
    )


def list_project_agents(project_id: int, *, include_unavailable: bool = True) -> list[ResolvedAgent]:
    global_config, _ = load_global_record()
    project_config, _ = load_project_record(project_id)
    execution = get_execution_config()
    inherit = bool(project_config.get("inherit_global_agents", True))
    bound = set(project_config.get("bound_agent_ids") or [])
    result = []
    for agent in global_config.get("agents") or []:
        if not isinstance(agent, dict) or not agent.get("id"):
            continue
        if not inherit and agent["id"] not in bound:
            continue
        resolved = _resolve(agent, project_config=project_config, execution=execution)
        if include_unavailable or resolved.available:
            result.append(resolved)
    return result


def get_project_default_agent_id(project_id: int) -> str:
    project_config, _ = load_project_record(project_id)
    agents = [agent for agent in list_project_agents(project_id) if agent.available]
    preferred = str(project_config.get("default_agent_id") or "")
    if preferred and any(agent.id == preferred for agent in agents):
        return preferred
    return agents[0].id if agents else ""


def resolve_project_agent(project_id: int, agent_id: str, *, include_secrets: bool = False) -> ResolvedAgent:
    target_id = _as_str(agent_id) or get_project_default_agent_id(project_id)
    if not target_id:
        raise AgentConfigError("该项目没有可用的 Agent。")
    global_config, _ = load_global_record()
    project_config, _ = load_project_record(project_id)
    inherit = bool(project_config.get("inherit_global_agents", True))
    bound = set(project_config.get("bound_agent_ids") or [])
    for agent in global_config.get("agents") or []:
        if not isinstance(agent, dict) or agent.get("id") != target_id:
            continue
        if not inherit and target_id not in bound:
            break
        return _resolve(agent, project_config=project_config, execution=get_execution_config())
    raise AgentConfigError(f"Agent {target_id} 在该项目中不可用。")


def list_global_agents_public() -> list[ResolvedAgent]:
    global_config, _ = load_global_record()
    execution = get_execution_config()
    return [
        _resolve(agent, project_config={}, execution=execution)
        for agent in global_config.get("agents") or []
        if isinstance(agent, dict) and agent.get("id")
    ]


def resolve_global_agent(agent_id: str) -> ResolvedAgent:
    global_config, _ = load_global_record()
    for agent in global_config.get("agents") or []:
        if isinstance(agent, dict) and agent.get("id") == agent_id:
            return _resolve(agent, project_config={}, execution=get_execution_config())
    raise AgentConfigError(f"Agent {agent_id} 不存在。")
