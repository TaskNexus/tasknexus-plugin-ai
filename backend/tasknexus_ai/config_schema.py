"""AI Agent 全局与项目配置：校验、密钥拆分与脱敏、有效 Agent 解析。

安全边界（见 docs/RUNTIME_CONTRACT.md 第 5 节）：
- executable / extra_args / env / options 只能在全局配置中设置（需要 platform.plugin_manage）。
- 项目级只能绑定全局 Agent、选择默认 Agent，并受限覆写 working_dir / default_model / timeout_seconds / secret_env。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from plugin_system.base import PluginGlobalConfigHandler, ProjectPluginConfigHandler
from plugin_system.crypto import decrypt_secret, encrypt_secret

from .providers import get_provider, get_provider_metadata

PLUGIN_ID = "ai"
SECRET_MASK = "***"
SECRET_KEEP_SENTINEL = "__TN_SECRET_KEEP__"
RUNNER_TOKEN_SECRET = "runner_token"
AGENT_SECRET_PREFIX = "agent_secret_env:"

EXECUTION_MODES = ("remote_runner", "local")
DEFAULT_WORKSPACE_ROOT = "/data/workspaces"
DEFAULT_HOME_ROOT = "/data/home"
DEFAULT_EXECUTION = {
    "mode": "remote_runner",
    "runner_url": "http://ai-agent-runner:8790",
    "default_timeout_seconds": 1800,
    "max_timeout_seconds": 7200,
    "max_concurrency": 4,
    "max_runs_per_user": 2,
    "workspace_root": DEFAULT_WORKSPACE_ROOT,
}

AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ENV_KEY_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]*$")
EXECUTABLE_PATTERN = re.compile(r"^[A-Za-z0-9_./+-]+$")
FORBIDDEN_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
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
    }
)
FORBIDDEN_ENV_PREFIXES = ("LD_", "DYLD_")
PROJECT_TOP_LEVEL_KEYS = frozenset({"inherit_global_agents", "bound_agent_ids", "default_agent_id", "agent_overrides"})
# 项目配置响应里附带的只读字段（来自全局配置），保存时忽略
PROJECT_READONLY_KEYS = frozenset({"workspace_root", "max_timeout_seconds"})
PROJECT_OVERRIDE_KEYS = frozenset({"working_dir", "default_model", "timeout_seconds", "secret_env"})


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


def is_within(path: str, root: str) -> bool:
    try:
        PurePosixPath(path).relative_to(PurePosixPath(root))
        return True
    except ValueError:
        return False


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


def _validate_secret_env(
    raw: Any,
    *,
    agent_id: str,
    existing_secrets: dict[str, Any],
    allowed_keys: list[str] | None,
    name: str,
) -> dict[str, str]:
    """返回 {secret_name: encrypted}。allowed_keys 为 None 表示厂商未启用、只做格式校验。"""
    if raw in (None, ""):
        raw = {}
    if not isinstance(raw, dict):
        raise AgentConfigError(f"{name} 必须是对象。")
    result: dict[str, str] = {}
    for raw_key, raw_value in raw.items():
        key = validate_env_key(raw_key, name)
        if allowed_keys is not None and key not in allowed_keys:
            raise AgentConfigError(f"{name} 不允许设置 {key}（厂商只声明了 {', '.join(allowed_keys) or '无'}）。")
        secret_name = _agent_secret_name(agent_id, key)
        encrypted = _keep_or_encrypt(raw_value, existing_secrets.get(secret_name))
        if encrypted:
            result[secret_name] = encrypted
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
    workspace_root = normalize_posix_dir(raw.get("workspace_root"), "execution.workspace_root") or DEFAULT_WORKSPACE_ROOT
    if workspace_root == "/":
        raise AgentConfigError("execution.workspace_root 不能是根目录。")
    return {
        "mode": mode,
        "runner_url": runner_url.rstrip("/"),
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
        "workspace_root": workspace_root,
    }


def _validate_options(raw: Any, provider_metadata: dict[str, Any] | None, name: str) -> dict[str, Any]:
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


def normalize_agent(
    raw: Any,
    index: int,
    *,
    existing_secrets: dict[str, Any],
    max_timeout: int,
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
    agent = {
        "id": agent_id,
        "name": _as_str(raw.get("name")) or agent_id,
        "provider": provider_key,
        "enabled": bool(raw.get("enabled", True)),
        "executable": executable,
        "default_model": _as_str(raw.get("default_model")),
        "available_models": [item for item in _as_str_list(raw.get("available_models"), f"{name_prefix}.available_models") if item.strip()],
        "working_dir": normalize_posix_dir(raw.get("working_dir"), f"{name_prefix}.working_dir", allow_placeholder=True),
        "home_dir": normalize_posix_dir(raw.get("home_dir"), f"{name_prefix}.home_dir"),
        "timeout_seconds": timeout_seconds,
        "extra_args": _as_str_list(raw.get("extra_args"), f"{name_prefix}.extra_args"),
        "env": env,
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


def _project_root(workspace_root: str, project_id: int) -> str:
    return str(PurePosixPath(workspace_root) / str(project_id))


def normalize_project_config(
    project_id: int,
    raw: Any,
    existing_secrets: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    existing_secrets = existing_secrets or {}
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
    project_root = _project_root(execution["workspace_root"], project_id)
    overrides: dict[str, dict[str, Any]] = {}
    secrets: dict[str, str] = {}
    for agent_id, raw_override in raw_overrides.items():
        name = f"agent_overrides.{agent_id}"
        agent = global_agents.get(agent_id)
        if agent is None:
            raise AgentConfigError(f"Agent {agent_id} 不存在于全局配置。")
        if not isinstance(raw_override, dict):
            raise AgentConfigError(f"{name} 必须是对象。")
        forbidden = sorted(set(raw_override) - PROJECT_OVERRIDE_KEYS)
        if forbidden:
            raise AgentConfigError(f"项目级不允许覆写 {', '.join(forbidden)}，这些只能在全局配置中设置。")
        override: dict[str, Any] = {}
        working_dir = normalize_posix_dir(raw_override.get("working_dir"), f"{name}.working_dir")
        if working_dir:
            if not is_within(working_dir, project_root):
                raise AgentConfigError(f"{name}.working_dir 必须位于 {project_root}/ 下。")
            override["working_dir"] = working_dir
        default_model = _as_str(raw_override.get("default_model"))
        if default_model:
            available = agent.get("available_models") or []
            if available and default_model not in available:
                raise AgentConfigError(f"{name}.default_model 必须在 {', '.join(available)} 内。")
            override["default_model"] = default_model
        timeout_seconds = _as_int(
            raw_override.get("timeout_seconds"),
            f"{name}.timeout_seconds",
            minimum=0,
            maximum=execution["max_timeout_seconds"],
            default=0,
        )
        if timeout_seconds:
            override["timeout_seconds"] = timeout_seconds
        provider = get_provider(agent.get("provider", ""))
        allowed_keys = get_provider_metadata(provider, agent["provider"])["secret_env_keys"] if provider is not None else []
        secrets.update(
            _validate_secret_env(
                raw_override.get("secret_env"),
                agent_id=agent_id,
                existing_secrets=existing_secrets,
                allowed_keys=allowed_keys,
                name=f"{name}.secret_env",
            )
        )
        if override:
            overrides[agent_id] = override
    config = {
        "inherit_global_agents": bool(raw.get("inherit_global_agents", True)),
        "bound_agent_ids": bound,
        "default_agent_id": default_agent_id,
        "agent_overrides": overrides,
    }
    return config, secrets


def serialize_project_config(config: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
    config = config if isinstance(config, dict) else {}
    overrides = copy.deepcopy(config.get("agent_overrides") or {})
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
        "workspace_root": execution["workspace_root"],
        "max_timeout_seconds": execution["max_timeout_seconds"],
    }


class AiProjectConfigHandler(ProjectPluginConfigHandler):
    plugin_id = PLUGIN_ID

    def get_default_config(self) -> dict[str, Any]:
        return {"inherit_global_agents": True, "bound_agent_ids": [], "default_agent_id": "", "agent_overrides": {}}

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
        return normalize_project_config(project.id, raw_config, existing_secrets if isinstance(existing_secrets, dict) else {})


def load_project_record(project_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    from projects.models import ProjectPluginConfig

    record = ProjectPluginConfig.objects.filter(project_id=project_id, plugin_id=PLUGIN_ID).first()
    if record is None:
        return AiProjectConfigHandler().get_default_config(), {}
    config = record.config if isinstance(record.config, dict) else {}
    secrets = record.secrets if isinstance(record.secrets, dict) else {}
    return config, secrets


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
    working_dir: str
    home_dir: str
    timeout_seconds: int
    extra_args: list[str]
    options: dict[str, Any]
    env: dict[str, str] = field(default_factory=dict, repr=False)

    def to_public_dict(self) -> dict[str, Any]:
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
        }

    def resolve_model(self, requested: str) -> str:
        requested = _as_str(requested)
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

    working_dir = override.get("working_dir") or agent.get("working_dir") or f"{execution['workspace_root']}/{{project_id}}"
    working_dir = working_dir.replace("{project_id}", str(project_id))
    home_dir = agent.get("home_dir") or f"{DEFAULT_HOME_ROOT}/{agent_id}"
    timeout = override.get("timeout_seconds") or agent.get("timeout_seconds") or execution["default_timeout_seconds"]
    timeout = min(int(timeout), execution["max_timeout_seconds"])

    env: dict[str, str] = {}
    if include_secrets:
        env.update(agent.get("env") or {})
        env.update(_decrypt_map(_collect_agent_secrets(global_secrets, agent_id)))
        env.update(_decrypt_map(_collect_agent_secrets(project_secrets, agent_id)))

    return ResolvedAgent(
        id=agent_id,
        name=agent.get("name") or agent_id,
        provider_key=provider_key,
        provider=provider,
        metadata=metadata,
        available=available,
        unavailable_reason=reason,
        executable=agent.get("executable") or metadata.get("default_executable") or provider_key,
        default_model=override.get("default_model") or agent.get("default_model") or "",
        available_models=list(agent.get("available_models") or []),
        working_dir=str(PurePosixPath(working_dir)),
        home_dir=str(PurePosixPath(home_dir)),
        timeout_seconds=timeout,
        extra_args=list(agent.get("extra_args") or []),
        options=dict(agent.get("options") or {}),
        env=env,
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
    """全部全局 Agent（不解密密钥），供项目设置页选择绑定。"""
    global_config, _ = load_global_record()
    execution = get_execution_config()
    return [
        _resolve(
            agent,
            project_id=0,
            project_config={},
            project_secrets={},
            global_secrets={},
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
