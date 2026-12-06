from __future__ import annotations

import copy
from typing import Any

from plugin_system.base import ProjectPluginConfigHandler
from plugin_system.crypto import decrypt_secret, encrypt_secret

PLUGIN_ID = "ai"
MODEL_PROTOCOL_OPENAI_COMPATIBLE = "openai_compatible"
MODEL_PROTOCOL_ANTHROPIC = "anthropic"
MODEL_PROTOCOL_GOOGLE = "google"
MODEL_PROTOCOLS = (
    MODEL_PROTOCOL_OPENAI_COMPATIBLE,
    MODEL_PROTOCOL_ANTHROPIC,
    MODEL_PROTOCOL_GOOGLE,
)
SECRET_MASK = "***"
SECRET_KEEP_SENTINEL = "__TN_SECRET_KEEP__"
API_KEY_SECRET_PREFIX = "model_group_api_key:"


class ModelGroupError(ValueError):
    pass


def resolve_model_protocol(group: dict[str, Any]) -> str:
    protocol = str(group.get("protocol") or "").strip()
    if protocol in MODEL_PROTOCOLS:
        return protocol
    if str(group.get("api_url") or "").strip():
        return MODEL_PROTOCOL_OPENAI_COMPATIBLE
    return MODEL_PROTOCOL_GOOGLE


def _api_key_secret_name(title: str) -> str:
    return f"{API_KEY_SECRET_PREFIX}{title}"


def _normalize_model_groups(
    raw_groups: Any,
    existing_secrets: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if not isinstance(raw_groups, list):
        raise ValueError("model_groups 必须为列表。")
    normalized_groups: list[dict[str, Any]] = []
    next_secrets: dict[str, str] = {}
    for index, raw_group in enumerate(raw_groups):
        if not isinstance(raw_group, dict):
            raise ValueError(f"model_groups[{index}] 必须为对象。")
        title = str(raw_group.get("title") or "").strip()
        if not title:
            raise ValueError(f"model_groups[{index}].title 不能为空。")
        raw_protocol = raw_group.get("protocol")
        if raw_protocol not in (None, "") and raw_protocol not in MODEL_PROTOCOLS:
            raise ValueError(
                f"model_groups[{index}].protocol 必须是 {', '.join(MODEL_PROTOCOLS)} 之一。"
            )
        api_url = str(raw_group.get("api_url") or "").strip()
        protocol = resolve_model_protocol({"protocol": raw_protocol, "api_url": api_url})
        raw_models = raw_group.get("models") if isinstance(raw_group.get("models"), list) else []
        models = [
            {
                "name": str(model.get("name") or "").strip(),
                "enabled": bool(model.get("enabled", True)),
            }
            for model in raw_models
            if isinstance(model, dict) and str(model.get("name") or "").strip()
        ]
        normalized_groups.append(
            {
                "title": title,
                "enabled": bool(raw_group.get("enabled", True)),
                "protocol": protocol,
                "api_url": api_url,
                "models": models,
            }
        )
        secret_key = _api_key_secret_name(title)
        raw_api_key = raw_group.get("api_key")
        if raw_api_key in (SECRET_MASK, SECRET_KEEP_SENTINEL):
            existing_encrypted = existing_secrets.get(secret_key)
            if isinstance(existing_encrypted, str) and existing_encrypted:
                next_secrets[secret_key] = existing_encrypted
        elif isinstance(raw_api_key, str) and raw_api_key.strip():
            next_secrets[secret_key] = encrypt_secret(raw_api_key.strip())
    return normalized_groups, next_secrets


def _normalize_mcp_servers(raw_servers: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_servers, list):
        raise ValueError("mcp_servers 必须为列表。")
    normalized: list[dict[str, Any]] = []
    for index, raw_server in enumerate(raw_servers):
        if not isinstance(raw_server, dict):
            raise ValueError(f"mcp_servers[{index}] 必须为对象。")
        server_id = str(raw_server.get("id") or "").strip()
        url = str(raw_server.get("url") or "").strip()
        if not server_id and not url:
            continue
        normalized.append(
            {
                "id": server_id,
                "name": str(raw_server.get("name") or server_id).strip(),
                "url": url,
                "enabled": bool(raw_server.get("enabled", True)),
                "description": str(raw_server.get("description") or "").strip(),
            }
        )
    return normalized


def load_project_ai_record(project_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    from projects.models import ProjectPluginConfig

    record = ProjectPluginConfig.objects.filter(
        project_id=project_id,
        plugin_id=PLUGIN_ID,
    ).first()
    if record is None:
        return {"model_groups": [], "mcp_servers": []}, {}
    config = record.config if isinstance(record.config, dict) else {}
    secrets = record.secrets if isinstance(record.secrets, dict) else {}
    return config, secrets


def get_project_model_groups(project_id: int, *, include_secrets: bool = False) -> list[dict[str, Any]]:
    config, secrets = load_project_ai_record(project_id)
    groups = config.get("model_groups") if isinstance(config.get("model_groups"), list) else []
    result: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        item = copy.deepcopy(group)
        if include_secrets:
            encrypted = secrets.get(_api_key_secret_name(str(group.get("title") or "")))
            item["api_key"] = decrypt_secret(encrypted) if encrypted else ""
        result.append(item)
    return result


def resolve_model_group(project_id: int, title: str) -> dict[str, Any]:
    for group in get_project_model_groups(project_id, include_secrets=True):
        if group.get("title") == title and group.get("enabled", True):
            if not str(group.get("api_key") or "").strip():
                raise ModelGroupError(f"模型组「{title}」未配置 API Key")
            return group
    raise ModelGroupError(f"模型组「{title}」不存在或已禁用")


def get_project_mcp_servers(project_id: int, *, enabled_only: bool = True) -> list[dict[str, Any]]:
    config, _ = load_project_ai_record(project_id)
    servers = config.get("mcp_servers") if isinstance(config.get("mcp_servers"), list) else []
    return [
        copy.deepcopy(server)
        for server in servers
        if isinstance(server, dict) and (not enabled_only or server.get("enabled", True))
    ]


class ModelGroupsService:
    def get_model_groups(self, project_id: int, *, include_secrets: bool = False) -> list[dict[str, Any]]:
        return get_project_model_groups(project_id, include_secrets=include_secrets)

    def resolve_model_group(self, project_id: int, title: str) -> dict[str, Any]:
        return resolve_model_group(project_id, title)

    def resolve_model_protocol(self, group: dict[str, Any]) -> str:
        return resolve_model_protocol(group)


class McpServersService:
    def get_mcp_servers(self, project_id: int, *, enabled_only: bool = True) -> list[dict[str, Any]]:
        return get_project_mcp_servers(project_id, enabled_only=enabled_only)


class AiProjectConfigHandler(ProjectPluginConfigHandler):
    plugin_id = PLUGIN_ID

    def get_default_config(self) -> dict[str, Any]:
        return {"model_groups": [], "mcp_servers": []}

    def validate_for_project_and_split(
        self,
        project: Any,
        raw_config: dict[str, Any],
        existing_config: dict[str, Any],
        existing_secrets: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        next_config = dict(existing_config)
        next_secrets = dict(existing_secrets)
        if "model_groups" in raw_config:
            groups, group_secrets = _normalize_model_groups(
                raw_config.get("model_groups"),
                existing_secrets,
            )
            next_config["model_groups"] = groups
            next_secrets = group_secrets
        if "mcp_servers" in raw_config:
            next_config["mcp_servers"] = _normalize_mcp_servers(raw_config.get("mcp_servers"))
        next_config.setdefault("model_groups", [])
        next_config.setdefault("mcp_servers", [])
        return next_config, next_secrets

    def serialize_for_project_with_secrets(
        self,
        project: Any,
        config: dict[str, Any],
        secrets: dict[str, Any],
    ) -> dict[str, Any]:
        groups = config.get("model_groups") if isinstance(config.get("model_groups"), list) else []
        serialized_groups = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            item = copy.deepcopy(group)
            secret_key = _api_key_secret_name(str(group.get("title") or ""))
            item["api_key"] = SECRET_MASK if secrets.get(secret_key) else ""
            serialized_groups.append(item)
        servers = config.get("mcp_servers") if isinstance(config.get("mcp_servers"), list) else []
        return {
            "model_groups": serialized_groups,
            "mcp_servers": copy.deepcopy(servers),
        }
