"""AI Agent 全局与项目配置：校验、密钥拆分与脱敏、有效 Agent 解析。

安全边界（见 docs/RUNTIME_CONTRACT.md 第 5 节）：
- executable / extra_args / env / options 只能在全局配置中设置（需要 platform.plugin_manage）。
- 项目级只能绑定全局 Agent、选择默认 Agent，并受限覆写 working_dir / default_model / timeout_seconds / secret_env。
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

from plugin_system.base import PluginGlobalConfigHandler, ProjectPluginConfigHandler
from plugin_system.crypto import decrypt_secret, encrypt_secret

from .providers import get_provider, get_provider_metadata, resolve_presets_for_provider, split_option_fields

PLUGIN_ID = "ai"
SECRET_MASK = "***"
SECRET_KEEP_SENTINEL = "__TN_SECRET_KEEP__"
RUNNER_TOKEN_SECRET = "runner_token"
AGENT_SECRET_PREFIX = "agent_secret_env:"

EXECUTION_MODES = ("remote_runner", "local")
DEFAULT_SANDBOX_ROOT = "/data/workspaces"
DEFAULT_HOME_ROOT = "/data/home"
DEFAULT_EXECUTION = {
    "mode": "remote_runner",
    "runner_url": "http://ai-agent-runner:8790",
    "runners": {},
    "default_timeout_seconds": 1800,
    "max_timeout_seconds": 7200,
    "max_concurrency": 4,
    "max_runs_per_user": 2,
    "max_automation_concurrency": 8,
}

AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RUNNER_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,24}$")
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
        "agent_overrides",
        "allow_workspace_dangerous_mode",
    }
)
PROJECT_READONLY_KEYS = frozenset({"workspace_root", "max_timeout_seconds"})
PROJECT_OVERRIDE_KEYS = frozenset({"default_model", "timeout_seconds", "credentials", "secret_env", "default_options"})
PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS = frozenset({"working_dir", "knowledge_dataset_ids", "knowledge_retrieval_mode"})


class AgentConfigError(ValueError):
    pass


# ---------------------------------------------------------------------------
# 基础校验工具
# ---------------------------------------------------------------------------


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
    key = _as_str(key)
    if not ENV_KEY_PATTERN.match(key):
        raise AgentConfigError(f"{name} 的键 {key!r} 只能包含大写字母、数字和下划线，且不能以数字开头。")
    if key in FORBIDDEN_ENV_KEYS or key.startswith(FORBIDDEN_ENV_PREFIXES):
        raise AgentConfigError(f"{name} 不允许设置 {key}。")
    return key


def normalize_posix_dir(value: Any, name: str, *, allow_placeholder: bool = False) -> str:
    """只做词法规范化：必须是绝对路径、不能包含 '..'。真正的白名单由执行端校验。"""
    text = _as_str(value)
    if not text:
        return ""
    check_text = text.replace("{project_id}", "0") if allow_placeholder else text
    if "\x00" in check_text or "\\" in check_text:
        raise AgentConfigError(f"{name} 不是合法的 POSIX 路径。")
    path = PurePosixPath(check_text)
    if not path.is_absolute():
        raise AgentConfigError(f"{name} 必须是绝对路径。")
    if ".." in path.parts:
        raise AgentConfigError(f"{name} 不能包含 '..'。")
    normalized = str(PurePosixPath(text))
    return normalized


def get_sandbox_root() -> str:
    raw = str(os.environ.get("AI_RUNNER_SANDBOX_ROOT") or "").strip()
    if not raw:
        return DEFAULT_SANDBOX_ROOT
    normalized = normalize_posix_dir(raw, "AI_RUNNER_SANDBOX_ROOT")
    if normalized == "/":
        return DEFAULT_SANDBOX_ROOT
    return normalized


def build_session_sandbox_dir(project_id: int, session_id: int) -> str:
    return str(PurePosixPath(get_sandbox_root()) / f"p_{int(project_id)}" / f"s_{int(session_id)}")


def _keep_or_encrypt(raw_value: Any, existing_encrypted: Any) -> str | None:
    """返回新的加密值；None 表示删除。"""
    if raw_value in (SECRET_MASK, SECRET_KEEP_SENTINEL):
        return existing_encrypted if isinstance(existing_encrypted, str) and existing_encrypted else None
    text = _as_str(raw_value)
    if not text:
        return None
    return encrypt_secret(text)


def _agent_secret_name(agent_id: str, key: str) -> str:
    return f"{AGENT_SECRET_PREFIX}{agent_id}:{key}"


def _collect_agent_secrets(secrets: dict[str, Any], agent_id: str) -> dict[str, str]:
    prefix = f"{AGENT_SECRET_PREFIX}{agent_id}:"
    return {
        name[len(prefix):]: value
        for name, value in secrets.items()
        if isinstance(name, str) and name.startswith(prefix) and isinstance(value, str) and value
    }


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
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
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


def _validate_secret_env(
    raw: Any,
    *,
    agent_id: str,
    existing_secrets: dict[str, Any],
    allowed_keys: list[str] | None,
    name: str,
    preserve_existing_only: bool = False,
) -> dict[str, str]:
    if raw in (None, ""):
        raw = {}
    if not isinstance(raw, dict):
        raise AgentConfigError(f"{name} 必须是对象。")
    result: dict[str, str] = {}
    for raw_key, raw_value in raw.items():
        key = validate_env_key(raw_key, name)
        secret_name = _agent_secret_name(agent_id, key)
        if preserve_existing_only:
            if raw_value in (SECRET_MASK, SECRET_KEEP_SENTINEL):
                existing_value = existing_secrets.get(secret_name)
                if isinstance(existing_value, str) and existing_value:
                    result[secret_name] = existing_value
                continue
            if not _as_str(raw_value):
                continue
            raise AgentConfigError(f"{name} 对应的厂商插件未启用，无法新增或修改密钥 {key}。")
        if allowed_keys is not None and key not in allowed_keys:
            raise AgentConfigError(f"{name} 不允许设置 {key}（厂商只声明了 {', '.join(allowed_keys) or '无'}）。")
        encrypted = _keep_or_encrypt(raw_value, existing_secrets.get(secret_name))
        if encrypted:
            result[secret_name] = encrypted
    return result


def _validate_credentials(
    raw: Any,
    *,
    provider_metadata: dict[str, Any] | None,
    existing_credentials: dict[str, Any] | None,
    name: str,
    preserve_existing_only: bool = False,
) -> dict[str, str]:
    if raw in (None, ""):
        raw = {}
    if not isinstance(raw, dict):
        raise AgentConfigError(f"{name} 必须是对象。")
    stored = existing_credentials if isinstance(existing_credentials, dict) else {}
    non_secret_fields = (
        {
            field["key"]: field
            for field in (provider_metadata.get("credential_fields") or [])
            if isinstance(field, dict) and field.get("key") and field.get("type") != "secret"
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
        if preserve_existing_only:
            if stored.get(key) == text:
                result[key] = text
                continue
            raise AgentConfigError(f"{name} 对应的厂商插件未启用，无法新增或修改 {key}。")
        if non_secret_fields is not None:
            field_def = non_secret_fields.get(key)
            if field_def is None:
                allowed_list = ", ".join(non_secret_fields.keys()) or "无"
                raise AgentConfigError(f"{name} 不允许设置 {key}（厂商只声明了 {allowed_list}）。")
            field_type = field_def.get("type")
            if field_type == "url" and not URL_VALUE_PATTERN.match(text):
                raise AgentConfigError(f"{name}.{key} 必须是合法的 http(s) 地址。")
            if field_type == "select":
                choices = [choice.get("value") for choice in field_def.get("choices") or [] if isinstance(choice, dict)]
                if text not in choices:
                    raise AgentConfigError(f"{name}.{key} 必须是 {', '.join(map(str, choices))} 之一。")
        result[key] = text
    return result


# ---------------------------------------------------------------------------
# 全局配置
# ---------------------------------------------------------------------------


def normalize_execution(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    mode = _as_str(raw.get("mode")) or DEFAULT_EXECUTION["mode"]
    if mode not in EXECUTION_MODES:
        raise AgentConfigError(f"execution.mode 必须是 {', '.join(EXECUTION_MODES)} 之一。")
    runner_url = _as_str(raw.get("runner_url")) or DEFAULT_EXECUTION["runner_url"]
    if not re.match(r"^https?://[^\s]+$", runner_url):
        raise AgentConfigError("execution.runner_url 必须是 http(s) 地址。")
    max_timeout = _as_int(
        raw.get("max_timeout_seconds"),
        "execution.max_timeout_seconds",
        minimum=60,
        maximum=86400,
        default=DEFAULT_EXECUTION["max_timeout_seconds"],
    )
    default_timeout = _as_int(
        raw.get("default_timeout_seconds"),
        "execution.default_timeout_seconds",
        minimum=30,
        maximum=max_timeout,
        default=min(DEFAULT_EXECUTION["default_timeout_seconds"], max_timeout),
    )
    raw_runners = raw.get("runners") or {}
    if not isinstance(raw_runners, dict):
        raise AgentConfigError("execution.runners 必须是对象。")
    runners: dict[str, dict[str, Any]] = {}
    for raw_key, raw_entry in raw_runners.items():
        runner_key = _as_str(raw_key)
        if not RUNNER_KEY_PATTERN.match(runner_key) or runner_key == "default":
            raise AgentConfigError(f"execution.runners 的键 {runner_key!r} 只能包含小写字母、数字和连字符，长度 1-25 且不能为 default。")
        if not isinstance(raw_entry, dict):
            raise AgentConfigError(f"execution.runners.{runner_key} 必须是对象。")
        entry_url = _as_str(raw_entry.get("url"))
        if not re.match(r"^https?://[^\s]+$", entry_url):
            raise AgentConfigError(f"execution.runners.{runner_key}.url 必须是 http(s) 地址。")
        entry_label = _as_str(raw_entry.get("label")) or runner_key
        runners[runner_key] = {
            "label": entry_label,
            "url": entry_url.rstrip("/"),
            "vpn": bool(raw_entry.get("vpn", False)),
        }
    return {
        "mode": mode,
        "runner_url": runner_url.rstrip("/"),
        "runners": runners,
        "default_timeout_seconds": default_timeout,
        "max_timeout_seconds": max_timeout,
        "max_concurrency": _as_int(
            raw.get("max_concurrency"),
            "execution.max_concurrency",
            minimum=1,
            maximum=256,
            default=DEFAULT_EXECUTION["max_concurrency"],
        ),
        "max_runs_per_user": _as_int(
            raw.get("max_runs_per_user"),
            "execution.max_runs_per_user",
            minimum=1,
            maximum=256,
            default=DEFAULT_EXECUTION["max_runs_per_user"],
        ),
        "max_automation_concurrency": _as_int(
            raw.get("max_automation_concurrency"),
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
            choices = [choice.get("value") for choice in field_def.get("choices") or [] if isinstance(choice, dict)]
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
    existing_secrets: dict[str, Any],
    max_timeout: int,
    available_runners: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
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
    credentials = _validate_credentials(
        raw.get("credentials"),
        provider_metadata=metadata,
        existing_credentials=None,
        name=f"{name_prefix}.credentials",
    )
    runner = _as_str(raw.get("runner"))
    if runner:
        if available_runners is None or runner not in available_runners:
            raise AgentConfigError(f"{name_prefix}.runner 指定的 Runner {runner!r} 不存在于 execution.runners 中。")
    agent = {
        "id": agent_id,
        "name": _as_str(raw.get("name")) or agent_id,
        "provider": provider_key,
        "enabled": bool(raw.get("enabled", True)),
        "runner": runner,
        "executable": executable,
        "default_model": default_model,
        "available_models": available_models,
        "home_dir": normalize_posix_dir(raw.get("home_dir"), f"{name_prefix}.home_dir"),
        "timeout_seconds": timeout_seconds,
        "extra_args": _as_str_list(raw.get("extra_args"), f"{name_prefix}.extra_args"),
        "env": env,
        "credentials": credentials,
        "options": _validate_options(raw.get("options"), metadata, f"{name_prefix}.options"),
    }
    if agent["available_models"] and agent["default_model"] and agent["default_model"] not in agent["available_models"]:
        raise AgentConfigError(f"{name_prefix}.default_model 必须在 available_models 内。")
    secrets = _validate_secret_env(
        raw.get("secret_env"),
        agent_id=agent_id,
        existing_secrets=existing_secrets,
        allowed_keys=metadata["secret_env_keys"] if metadata is not None else None,
        name=f"{name_prefix}.secret_env",
    )
    return agent, secrets


def normalize_global_config(raw: Any, existing_secrets: dict[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    existing_secrets = existing_secrets or {}
    raw = raw if isinstance(raw, dict) else {}
    execution = normalize_execution(raw.get("execution"))
    secrets: dict[str, str] = {}
    raw_execution = raw.get("execution") if isinstance(raw.get("execution"), dict) else {}
    token = _keep_or_encrypt(raw_execution.get("runner_token", SECRET_KEEP_SENTINEL), existing_secrets.get(RUNNER_TOKEN_SECRET))
    if token:
        secrets[RUNNER_TOKEN_SECRET] = token
    raw_agents = raw.get("agents") or []
    if not isinstance(raw_agents, list):
        raise AgentConfigError("agents 必须是列表。")
    agents = []
    seen: set[str] = set()
    for index, raw_agent in enumerate(raw_agents):
        agent, agent_secrets = normalize_agent(
            raw_agent,
            index,
            existing_secrets=existing_secrets,
            max_timeout=execution["max_timeout_seconds"],
            available_runners=execution["runners"],
        )
        if agent["id"] in seen:
            raise AgentConfigError(f"Agent ID {agent['id']} 重复。")
        seen.add(agent["id"])
        agents.append(agent)
        secrets.update(agent_secrets)
    return {"execution": execution, "agents": agents}, secrets


def serialize_global_config(config: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
    config = config if isinstance(config, dict) else {}
    try:
        execution = normalize_execution(config.get("execution"))
    except AgentConfigError:
        execution = dict(DEFAULT_EXECUTION)
    execution["runner_token"] = SECRET_MASK if secrets.get(RUNNER_TOKEN_SECRET) else ""
    agents = []
    for agent in config.get("agents") or []:
        if not isinstance(agent, dict):
            continue
        item = copy.deepcopy(agent)
        item.pop("working_dir", None)
        item["credentials"] = dict(agent.get("credentials") or {})
        item["secret_env"] = {key: SECRET_MASK for key in _collect_agent_secrets(secrets, str(agent.get("id") or ""))}
        agents.append(item)
    return {"execution": execution, "agents": agents}


class AiGlobalConfigHandler(PluginGlobalConfigHandler):
    plugin_id = PLUGIN_ID

    def get_default_config(self) -> dict:
        return {"execution": dict(DEFAULT_EXECUTION), "agents": []}

    def serialize_config(self, config: dict) -> dict:
        return serialize_global_config(config, {})

    def serialize_with_secrets(self, config: dict, secrets: dict) -> dict:
        return serialize_global_config(config, secrets if isinstance(secrets, dict) else {})

    def validate_config(self, config: object) -> dict:
        normalized, _ = normalize_global_config(config, {})
        return normalized

    def validate_and_split(self, raw_config: object, existing_config: dict, existing_secrets: dict) -> tuple[dict, dict]:
        return normalize_global_config(raw_config, existing_secrets if isinstance(existing_secrets, dict) else {})


def load_global_record() -> tuple[dict[str, Any], dict[str, Any]]:
    from plugin_system.models import PluginGlobalConfig

    record = PluginGlobalConfig.objects.filter(plugin_id=PLUGIN_ID).first()
    if record is None:
        return {"execution": dict(DEFAULT_EXECUTION), "agents": []}, {}
    config = record.config if isinstance(record.config, dict) else {}
    secrets = record.secrets if isinstance(record.secrets, dict) else {}
    return config, secrets


def get_execution_config(*, include_secrets: bool = False) -> dict[str, Any]:
    config, secrets = load_global_record()
    try:
        execution = normalize_execution(config.get("execution"))
    except AgentConfigError:
        execution = dict(DEFAULT_EXECUTION)
    if include_secrets:
        encrypted = secrets.get(RUNNER_TOKEN_SECRET)
        execution["runner_token"] = decrypt_secret(encrypted) if encrypted else ""
    return execution


def list_global_agents() -> list[dict[str, Any]]:
    config, _ = load_global_record()
    return [copy.deepcopy(agent) for agent in config.get("agents") or [] if isinstance(agent, dict) and agent.get("id")]


# ---------------------------------------------------------------------------
# 项目配置
# ---------------------------------------------------------------------------


def normalize_project_config(
    project_id: int,
    raw: Any,
    existing_secrets: dict[str, Any] | None = None,
    existing_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    existing_secrets = existing_secrets or {}
    existing_overrides = (
        existing_config.get("agent_overrides")
        if isinstance(existing_config, dict) and isinstance(existing_config.get("agent_overrides"), dict)
        else {}
    )
    if raw in (None, ""):
        raw = {}
    if not isinstance(raw, dict):
        raise AgentConfigError("项目 AI 配置必须是对象。")
    raw = {key: value for key, value in raw.items() if key not in PROJECT_READONLY_KEYS}
    unknown = sorted(set(raw) - PROJECT_TOP_LEVEL_KEYS)
    if unknown:
        raise AgentConfigError(f"项目级不允许设置 {', '.join(unknown)}。")

    execution = get_execution_config()
    global_agents = {agent["id"]: agent for agent in list_global_agents()}
    bound = []
    for agent_id in _as_str_list(raw.get("bound_agent_ids"), "bound_agent_ids"):
        if agent_id not in global_agents:
            raise AgentConfigError(f"Agent {agent_id} 不存在于全局配置。")
        if agent_id not in bound:
            bound.append(agent_id)
    default_agent_id = _as_str(raw.get("default_agent_id"))
    if default_agent_id and default_agent_id not in global_agents:
        raise AgentConfigError(f"默认 Agent {default_agent_id} 不存在于全局配置。")

    raw_overrides = raw.get("agent_overrides") or {}
    if not isinstance(raw_overrides, dict):
        raise AgentConfigError("agent_overrides 必须是对象。")
    overrides: dict[str, dict[str, Any]] = {}
    secrets: dict[str, str] = {}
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
        existing_override = existing_overrides.get(agent_id) if isinstance(existing_overrides.get(agent_id), dict) else {}
        override_credentials = _validate_credentials(
            cleaned_override.get("credentials"),
            provider_metadata=metadata,
            existing_credentials=existing_override.get("credentials"),
            name=f"{name}.credentials",
            preserve_existing_only=metadata is None,
        )
        override_secrets = _validate_secret_env(
            cleaned_override.get("secret_env"),
            agent_id=agent_id,
            existing_secrets=existing_secrets,
            allowed_keys=metadata["secret_env_keys"] if metadata is not None else None,
            name=f"{name}.secret_env",
            preserve_existing_only=metadata is None,
        )
        if metadata is not None:
            url_keys = {
                field["key"]
                for field in metadata.get("credential_fields") or []
                if isinstance(field, dict) and field.get("type") == "url"
            }
            if any(key in url_keys for key in override_credentials) and not override_secrets:
                raise AgentConfigError("项目级配置自定义 Base URL 时必须同时配置项目级 API Key，不能复用全局凭证。")
        if override_credentials:
            override["credentials"] = override_credentials
        raw_default_options = cleaned_override.get("default_options")
        if raw_default_options not in (None, ""):
            default_options = validate_runtime_options(
                raw_default_options,
                metadata,
                f"{name}.default_options",
            )
            if default_options:
                override["default_options"] = default_options
        secrets.update(override_secrets)
        if override:
            overrides[agent_id] = override
    config = {
        "inherit_global_agents": bool(raw.get("inherit_global_agents", True)),
        "bound_agent_ids": bound,
        "default_agent_id": default_agent_id,
        "agent_overrides": overrides,
        "allow_workspace_dangerous_mode": bool(raw.get("allow_workspace_dangerous_mode", False)),
    }
    return config, secrets


def serialize_project_config(config: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
    config = config if isinstance(config, dict) else {}
    overrides = {}
    for agent_id, raw_override in (config.get("agent_overrides") or {}).items():
        if not isinstance(raw_override, dict):
            continue
        cleaned = {
            key: copy.deepcopy(value)
            for key, value in raw_override.items()
            if key not in PROJECT_LEGACY_IGNORED_OVERRIDE_KEYS
        }
        if cleaned:
            overrides[agent_id] = cleaned
    secret_agents = {
        name[len(AGENT_SECRET_PREFIX):].split(":", 1)[0]
        for name in secrets
        if isinstance(name, str) and name.startswith(AGENT_SECRET_PREFIX)
    }
    for agent_id in secret_agents:
        override = overrides.setdefault(agent_id, {})
        override["secret_env"] = {key: SECRET_MASK for key in _collect_agent_secrets(secrets, agent_id)}
    execution = get_execution_config()
    return {
        "inherit_global_agents": bool(config.get("inherit_global_agents", True)),
        "bound_agent_ids": list(config.get("bound_agent_ids") or []),
        "default_agent_id": str(config.get("default_agent_id") or ""),
        "agent_overrides": overrides,
        "allow_workspace_dangerous_mode": bool(config.get("allow_workspace_dangerous_mode", False)),
        "max_timeout_seconds": execution["max_timeout_seconds"],
    }


class AiProjectConfigHandler(ProjectPluginConfigHandler):
    plugin_id = PLUGIN_ID

    def get_default_config(self) -> dict[str, Any]:
        return {
            "inherit_global_agents": True,
            "bound_agent_ids": [],
            "default_agent_id": "",
            "agent_overrides": {},
            "allow_workspace_dangerous_mode": False,
        }

    def serialize_for_project(self, project: Any, config: dict[str, Any]) -> dict[str, Any]:
        return serialize_project_config(config, {})

    def serialize_for_project_with_secrets(self, project: Any, config: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
        return serialize_project_config(config, secrets if isinstance(secrets, dict) else {})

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
        return normalize_project_config(
            project.id,
            raw_config,
            existing_secrets if isinstance(existing_secrets, dict) else {},
            existing_config if isinstance(existing_config, dict) else {},
        )


def load_project_record(project_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    from projects.models import ProjectPluginConfig

    record = ProjectPluginConfig.objects.filter(project_id=project_id, plugin_id=PLUGIN_ID).first()
    if record is None:
        return AiProjectConfigHandler().get_default_config(), {}
    config = record.config if isinstance(record.config, dict) else {}
    secrets = record.secrets if isinstance(record.secrets, dict) else {}
    return config, secrets


def project_allows_workspace_dangerous_mode(project_id: int) -> bool:
    config, _ = load_project_record(int(project_id))
    return bool(config.get("allow_workspace_dangerous_mode", False))


# ---------------------------------------------------------------------------
# 有效 Agent 解析
# ---------------------------------------------------------------------------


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
    home_dir: str
    timeout_seconds: int
    extra_args: list[str]
    options: dict[str, Any]
    env: dict[str, str] = field(default_factory=dict, repr=False)
    runner: str = ""
    relay_supported: bool = False
    relay_protocol: str = ""
    relay_base_url_env_key: str = ""
    relay_key_env_key: str = ""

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
            explicit = validate_runtime_options(options, self.metadata, "options")
            effective.update(explicit)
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
            "runner": self.runner,
            "default_model": self.default_model,
            "available_models": list(self.available_models),
            "supports_native_session": bool(self.metadata.get("supports_native_session")),
            "supports_model_override": bool(self.metadata.get("supports_model_override")),
            "supports_dynamic_mcp": bool(self.metadata.get("supports_dynamic_mcp")),
            "supported_presets": copy.deepcopy(self.metadata.get("supported_presets") or {}),
            "runtime_option_fields": copy.deepcopy(runtime_fields),
            "default_options": self.runtime_default_options(),
            "relay_supported": bool(self.relay_supported),
            "relay_protocol": self.relay_protocol,
            "relay_base_url_env_key": self.relay_base_url_env_key,
            "relay_key_env_key": self.relay_key_env_key,
        }

    def resolve_model(self, requested: str) -> str:
        requested = validate_model_name(requested, "model")
        if not requested:
            return self.default_model
        if not self.metadata.get("supports_model_override"):
            raise AgentConfigError(f"Agent {self.name} 不支持指定模型。")
        if self.available_models and requested not in self.available_models:
            raise AgentConfigError(f"模型 {requested} 不在 Agent {self.name} 允许的列表内。")
        return requested


def _decrypt_map(encrypted: dict[str, str]) -> dict[str, str]:
    result = {}
    for key, value in encrypted.items():
        try:
            result[key] = decrypt_secret(value)
        except Exception:
            continue
    return result


def _resolve(
    agent: dict[str, Any],
    *,
    project_id: int,
    project_config: dict[str, Any],
    project_secrets: dict[str, Any],
    global_secrets: dict[str, Any],
    execution: dict[str, Any],
    include_secrets: bool,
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

    base_home_dir = agent.get("home_dir") or f"{DEFAULT_HOME_ROOT}/{agent_id}"
    global_credentials = dict(agent.get("credentials") or {})
    project_credentials = dict(override.get("credentials") or {})
    project_secret_map = _collect_agent_secrets(project_secrets, agent_id)
    credential_fields = metadata.get("credential_fields") or []
    credential_keys = {field["key"] for field in credential_fields if isinstance(field, dict) and field.get("key")}
    url_keys = {
        field["key"]
        for field in credential_fields
        if isinstance(field, dict) and field.get("type") == "url" and field.get("key")
    }
    has_project_bundle = bool(project_secret_map or project_credentials)
    has_project_custom_url = any(key in url_keys and _as_str(value) for key, value in project_credentials.items())
    home_dir = (
        str(PurePosixPath(base_home_dir) / f"project_{project_id}")
        if (project_id and has_project_custom_url)
        else base_home_dir
    )
    timeout = override.get("timeout_seconds") or agent.get("timeout_seconds") or execution["default_timeout_seconds"]
    timeout = min(int(timeout), execution["max_timeout_seconds"])

    global_secret_map = _collect_agent_secrets(global_secrets, agent_id)
    configured_env_keys: set[str] = set()
    if has_project_bundle:
        configured_env_keys.update(
            key
            for key, value in (agent.get("env") or {}).items()
            if key not in credential_keys and _as_str(value)
        )
        configured_env_keys.update(key for key, value in project_credentials.items() if _as_str(value))
        configured_env_keys.update(project_secret_map.keys())
    else:
        configured_env_keys.update(key for key, value in (agent.get("env") or {}).items() if _as_str(value))
        configured_env_keys.update(key for key, value in global_credentials.items() if _as_str(value))
        configured_env_keys.update(global_secret_map.keys())

    env: dict[str, str] = {}
    if include_secrets:
        if has_project_bundle:
            env.update({key: value for key, value in (agent.get("env") or {}).items() if key not in credential_keys})
            env.update(project_credentials)
            env.update(_decrypt_map(project_secret_map))
        else:
            env.update(agent.get("env") or {})
            env.update(global_credentials)
            env.update(_decrypt_map(global_secret_map))

    from .services.relay_specs import describe_provider_relay

    relay_info = describe_provider_relay(provider_key, configured_env_keys, provider)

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
        home_dir=str(PurePosixPath(home_dir)),
        timeout_seconds=timeout,
        extra_args=list(agent.get("extra_args") or []),
        options=merged_options,
        env=env,
        runner=_as_str(agent.get("runner")),
        relay_supported=bool(relay_info["relay_supported"]) and available,
        relay_protocol=str(relay_info["relay_protocol"] or ""),
        relay_base_url_env_key=str(relay_info["relay_base_url_env_key"] or ""),
        relay_key_env_key=str(relay_info["relay_key_env_key"] or ""),
    )


def list_project_agents(project_id: int, *, include_unavailable: bool = True) -> list[ResolvedAgent]:
    global_config, global_secrets = load_global_record()
    project_config, project_secrets = load_project_record(project_id)
    execution = get_execution_config()
    inherit = bool(project_config.get("inherit_global_agents", True))
    bound = set(project_config.get("bound_agent_ids") or [])
    result = []
    for agent in global_config.get("agents") or []:
        if not isinstance(agent, dict) or not agent.get("id"):
            continue
        if not inherit and agent["id"] not in bound:
            continue
        resolved = _resolve(
            agent,
            project_id=project_id,
            project_config=project_config,
            project_secrets=project_secrets,
            global_secrets=global_secrets,
            execution=execution,
            include_secrets=False,
        )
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


def resolve_project_agent(project_id: int, agent_id: str, *, include_secrets: bool = True) -> ResolvedAgent:
    agent_id = _as_str(agent_id) or get_project_default_agent_id(project_id)
    if not agent_id:
        raise AgentConfigError("该项目没有可用的 Agent。")
    global_config, global_secrets = load_global_record()
    project_config, project_secrets = load_project_record(project_id)
    inherit = bool(project_config.get("inherit_global_agents", True))
    bound = set(project_config.get("bound_agent_ids") or [])
    for agent in global_config.get("agents") or []:
        if not isinstance(agent, dict) or agent.get("id") != agent_id:
            continue
        if not inherit and agent_id not in bound:
            break
        return _resolve(
            agent,
            project_id=project_id,
            project_config=project_config,
            project_secrets=project_secrets,
            global_secrets=global_secrets,
            execution=get_execution_config(),
            include_secrets=include_secrets,
        )
    raise AgentConfigError(f"Agent {agent_id} 在该项目中不可用。")


def list_global_agents_public() -> list[ResolvedAgent]:
    global_config, global_secrets = load_global_record()
    execution = get_execution_config()
    return [
        _resolve(
            agent,
            project_id=0,
            project_config={},
            project_secrets={},
            global_secrets=global_secrets,
            execution=execution,
            include_secrets=False,
        )
        for agent in global_config.get("agents") or []
        if isinstance(agent, dict) and agent.get("id")
    ]


def resolve_global_agent(agent_id: str) -> ResolvedAgent:
    """不带项目的解析，仅用于管理员检测可用性。"""
    global_config, global_secrets = load_global_record()
    for agent in global_config.get("agents") or []:
        if isinstance(agent, dict) and agent.get("id") == agent_id:
            return _resolve(
                agent,
                project_id=0,
                project_config={},
                project_secrets={},
                global_secrets=global_secrets,
                execution=get_execution_config(),
                include_secrets=True,
            )
    raise AgentConfigError(f"Agent {agent_id} 不存在。")


def resolve_global_probe_context(
    *,
    agent_id: str = "",
    provider_key: str = "",
    runner: str | None = None,
    executable: str = "",
    home_dir: str = "",
    credentials: dict[str, Any] | None = None,
    secret_env: dict[str, Any] | None = None,
    env: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
) -> ResolvedAgent:
    global_config, global_secrets = load_global_record()
    saved_agent = None
    clean_agent_id = _as_str(agent_id)
    if clean_agent_id:
        for item in global_config.get("agents") or []:
            if isinstance(item, dict) and item.get("id") == clean_agent_id:
                saved_agent = item
                break
    resolved_provider_key = _as_str(provider_key) or (str(saved_agent.get("provider") or "") if saved_agent else "")
    if not resolved_provider_key:
        raise AgentConfigError("缺少厂商标识（provider）。")
    provider = get_provider(resolved_provider_key)
    metadata = (
        get_provider_metadata(provider, resolved_provider_key)
        if provider is not None
        else {"display_name": resolved_provider_key}
    )
    resolved_id = clean_agent_id or resolved_provider_key
    raw_executable = _as_str(executable) or (str(saved_agent.get("executable") or "") if saved_agent else "")
    if raw_executable and not EXECUTABLE_PATTERN.match(raw_executable):
        raise AgentConfigError("executable 只能是命令名或绝对路径。")
    resolved_executable = raw_executable or metadata.get("default_executable") or resolved_provider_key
    resolved_home = normalize_posix_dir(
        home_dir if home_dir else (saved_agent.get("home_dir") if saved_agent else ""),
        "home_dir",
    ) or f"{DEFAULT_HOME_ROOT}/{resolved_id}"
    base_env_raw = env if env is not None else (saved_agent.get("env") if saved_agent else {})
    if not isinstance(base_env_raw, dict):
        raise AgentConfigError("env 必须是对象。")
    merged_env = {validate_env_key(key, "env"): str(value) for key, value in base_env_raw.items() if str(key).strip()}
    raw_credentials = credentials if credentials is not None else (saved_agent.get("credentials") if saved_agent else {})
    validated_credentials = _validate_credentials(
        raw_credentials,
        provider_metadata=metadata if provider is not None else None,
        existing_credentials=None,
        name="credentials",
    )
    merged_env.update(validated_credentials)
    saved_secret_map = _decrypt_map(_collect_agent_secrets(global_secrets, clean_agent_id)) if clean_agent_id else {}
    allowed_secret_keys = set(metadata.get("secret_env_keys") or []) if provider is not None else None
    if secret_env is not None:
        if not isinstance(secret_env, dict):
            raise AgentConfigError("secret_env 必须是对象。")
        for raw_key, raw_value in secret_env.items():
            key = validate_env_key(raw_key, "secret_env")
            if allowed_secret_keys is not None and key not in allowed_secret_keys:
                continue
            value = str(raw_value or "")
            if value == SECRET_MASK:
                if key in saved_secret_map:
                    merged_env[key] = saved_secret_map[key]
            elif value.strip():
                merged_env[key] = value.strip()
    else:
        for key, value in saved_secret_map.items():
            if allowed_secret_keys is None or key in allowed_secret_keys:
                merged_env[key] = value
    resolved_options = (
        dict(options)
        if isinstance(options, dict)
        else dict(saved_agent.get("options") or {}) if saved_agent else {}
    )
    resolved_runner = _as_str(runner) if runner is not None else (_as_str(saved_agent.get("runner")) if saved_agent else "")
    return ResolvedAgent(
        id=resolved_id,
        name=(saved_agent.get("name") if saved_agent else "") or resolved_id,
        provider_key=resolved_provider_key,
        provider=provider,
        metadata=metadata,
        available=provider is not None,
        unavailable_reason="" if provider is not None else f"厂商插件 {resolved_provider_key} 未安装或未启用。",
        executable=resolved_executable,
        default_model="",
        available_models=[],
        home_dir=str(PurePosixPath(resolved_home)),
        timeout_seconds=15,
        extra_args=[],
        options=resolved_options,
        env=merged_env,
        runner=resolved_runner,
    )
