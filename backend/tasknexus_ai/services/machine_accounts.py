from __future__ import annotations

import json
import re
from typing import Any

from config.permissions import check_platform_permission, check_project_permission
from django.db import IntegrityError, transaction
from django.utils import timezone
from plugin_system.crypto import decrypt_secret, encrypt_secret
from plugin_system.sdk.services import get_service
from projects.models import Project
from rest_framework.exceptions import PermissionDenied

from ..config_schema import (
    SECRET_KEEP_SENTINEL,
    SECRET_MASK,
    AgentConfigError,
    validate_credentials,
    validate_env_key,
    validate_model_name,
)
from ..models import AiMachineAccount
from ..providers import AUTH_MODES, get_provider, get_provider_metadata, list_provider_metadata
from ..runners import ClientAgentTransport, TransportError
from .errors import AgentRunError

AI_SANDBOX_WORKSPACE = "ai-sandbox"
PROVIDER_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def require_plugin_manage(user, action_label: str) -> None:
    try:
        check_platform_permission(user, "platform.plugin_manage")
    except PermissionDenied:
        raise AgentRunError(f"{action_label}需要插件管理权限。", code="forbidden", status=403)


def get_modules_service():
    service = get_service("client_agent.modules")
    if service is None:
        raise AgentRunError("客户端代理模块服务未就绪。", code="provider_unavailable", status=503)
    return service


def get_vpn_status(client_agent_id: int) -> dict[str, Any] | None:
    vpn_service = get_service("vpn.egress")
    if vpn_service is None:
        return None
    raw = vpn_service.status(int(client_agent_id))
    return dict(raw) if isinstance(raw, dict) else None


def is_vpn_healthy(client_agent_id: int) -> tuple[bool, str]:
    status_info = get_vpn_status(client_agent_id)
    if status_info is None:
        return False, "VPN 插件未启用，无法使用 VPN 出口。"
    if status_info.get("healthy"):
        return True, ""
    detail = str(status_info.get("error") or "").strip()
    return False, f"构建机 VPN 不可用：{detail}" if detail else "构建机 VPN 不可用。"


def get_vpn_proxy_env(client_agent_id: int) -> dict[str, str]:
    vpn_service = get_service("vpn.egress")
    if vpn_service is None:
        raise AgentRunError("VPN 插件未启用，无法使用 VPN 出口。", code="vpn_unavailable", status=503)
    proxy_env = vpn_service.proxy_env(int(client_agent_id), for_task=False)
    return {str(key): str(value) for key, value in (proxy_env or {}).items() if value}


def decrypt_secret_env(account: AiMachineAccount) -> dict[str, str]:
    if not account.secret_env_encrypted:
        return {}
    raw = json.loads(decrypt_secret(account.secret_env_encrypted))
    return {str(key): str(value) for key, value in raw.items() if str(value)}


def encrypt_secret_env(secret_env: dict[str, str]) -> str:
    cleaned = {str(key): str(value) for key, value in secret_env.items() if str(value)}
    if not cleaned:
        return ""
    return encrypt_secret(json.dumps(cleaned, ensure_ascii=False, sort_keys=True))


def account_home_mode(account: AiMachineAccount | None) -> str:
    if account is not None and account.auth_mode == "browser_oauth":
        return "provider_auth"
    return "session"


def resolve_account_env(account: AiMachineAccount) -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in (account.credentials or {}).items():
        if str(value):
            env[str(key)] = str(value)
    env.update(decrypt_secret_env(account))
    if account.egress == AiMachineAccount.EGRESS_VPN:
        env.update(get_vpn_proxy_env(account.client_agent_id))
    return env


def _module_state_for_provider(agent_info: dict[str, Any] | None, provider_key: str) -> dict[str, Any] | None:
    if agent_info is None:
        return None
    target_id = f"ai.{provider_key}"
    for entry in agent_info.get("modules_state") or []:
        if entry.get("id") == target_id:
            return dict(entry)
    return None


def serialize_machine_account(
    account: AiMachineAccount,
    *,
    agent_map: dict[int, dict[str, Any]] | None = None,
    provider_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if agent_map is None:
        service = get_service("client_agent.modules")
        info = service.get_agent_info(account.client_agent_id) if service is not None else None
    else:
        info = agent_map.get(account.client_agent_id)
    if provider_map is None:
        provider = get_provider(account.provider_key)
        metadata = get_provider_metadata(provider, account.provider_key) if provider is not None else None
    else:
        metadata = provider_map.get(account.provider_key)
    secret_env = decrypt_secret_env(account)
    vpn_info = get_vpn_status(account.client_agent_id) if account.egress == AiMachineAccount.EGRESS_VPN else None
    return {
        "id": account.id,
        "client_agent_id": account.client_agent_id,
        "agent_name": info["name"] if info else f"#{account.client_agent_id}",
        "agent_status": info["status"] if info else "MISSING",
        "agent_os": info["os"] if info else "",
        "agent_arch": info["arch"] if info else "",
        "provider_key": account.provider_key,
        "provider_display_name": (metadata.get("display_name") if metadata else "") or account.provider_key,
        "provider_enabled": metadata is not None,
        "auth_mode": account.auth_mode,
        "credentials": dict(account.credentials or {}),
        "secret_env": {key: SECRET_MASK for key in sorted(secret_env.keys())},
        "has_secret_env": bool(secret_env),
        "max_concurrency": account.max_concurrency,
        "egress": account.egress,
        "status": account.status,
        "cli_version": account.cli_version,
        "checked_at": account.checked_at.isoformat() if account.checked_at else None,
        "error": account.error,
        "available_models": list(account.available_models or []),
        "module_state": _module_state_for_provider(info, account.provider_key),
        "vpn_status": vpn_info,
        "created_at": account.created_at.isoformat() if account.created_at else None,
        "updated_at": account.updated_at.isoformat() if account.updated_at else None,
    }


def list_ai_client_agents(user, *, project_id: Any = None, feature: str = "ai") -> list[dict[str, Any]]:
    if project_id in (None, ""):
        require_plugin_manage(user, "查看 AI 构建机列表")
    else:
        try:
            project = Project.objects.get(id=int(project_id))
        except (TypeError, ValueError, Project.DoesNotExist):
            raise AgentRunError("项目不存在。", code="not_found", status=404)
        try:
            check_project_permission(user, project, "agent.chat")
        except PermissionDenied:
            raise AgentRunError("没有项目访问权限。", code="forbidden", status=403)
    agents = get_modules_service().list_agents(feature=feature)
    account_counts: dict[int, int] = {}
    for row in AiMachineAccount.objects.values_list("client_agent_id", flat=True):
        account_counts[row] = account_counts.get(row, 0) + 1
    result: list[dict[str, Any]] = []
    for item in agents:
        result.append(
            {
                "id": item["id"],
                "name": item["name"],
                "status": item["status"],
                "os": item["os"],
                "arch": item["arch"],
                "features": list(item.get("features") or []),
                "modules_state": list(item.get("modules_state") or []),
                "account_count": account_counts.get(item["id"], 0),
            }
        )
    return result


def list_machine_accounts(
    user,
    *,
    client_agent_id: Any = None,
    provider_key: str = "",
) -> list[dict[str, Any]]:
    require_plugin_manage(user, "查看构建机 AI 账号")
    queryset = AiMachineAccount.objects.all()
    if client_agent_id not in (None, ""):
        try:
            queryset = queryset.filter(client_agent_id=int(client_agent_id))
        except (TypeError, ValueError):
            raise AgentRunError("无效的 client_agent_id。")
    clean_provider = str(provider_key or "").strip()
    if clean_provider:
        queryset = queryset.filter(provider_key=clean_provider)
    service = get_service("client_agent.modules")
    agent_map = {item["id"]: item for item in service.list_agents()} if service is not None else {}
    provider_map = {item["provider"]: item for item in list_provider_metadata()}
    return [serialize_machine_account(item, agent_map=agent_map, provider_map=provider_map) for item in queryset]


def get_machine_account(user, account_id: int) -> dict[str, Any]:
    require_plugin_manage(user, "查看构建机 AI 账号")
    account = AiMachineAccount.objects.filter(id=int(account_id)).first()
    if account is None:
        raise AgentRunError("构建机 AI 账号不存在。", code="not_found", status=404)
    return serialize_machine_account(account)


def _merge_secret_env(
    raw: Any,
    *,
    existing: dict[str, str],
    allowed_keys: list[str] | None,
) -> dict[str, str]:
    if raw is None:
        return dict(existing)
    if not isinstance(raw, dict):
        raise AgentRunError("secret_env 必须是对象。")
    merged: dict[str, str] = {}
    for raw_key, raw_value in raw.items():
        try:
            key = validate_env_key(raw_key, "secret_env")
        except AgentConfigError as exc:
            raise AgentRunError(str(exc)) from exc
        if allowed_keys is not None and key not in allowed_keys:
            allowed_text = ", ".join(allowed_keys) or "无"
            raise AgentRunError(f"secret_env 不允许设置 {key}（厂商只声明了 {allowed_text}）。")
        if raw_value in (SECRET_MASK, SECRET_KEEP_SENTINEL):
            if key in existing:
                merged[key] = existing[key]
            continue
        text = str(raw_value or "").strip()
        if text:
            merged[key] = text
    return merged


def create_machine_account(user, payload: dict[str, Any]) -> dict[str, Any]:
    require_plugin_manage(user, "创建构建机 AI 账号")
    try:
        client_agent_id = int(payload.get("client_agent_id"))
    except (TypeError, ValueError):
        raise AgentRunError("缺少或无效的 client_agent_id。")
    agent_info = get_modules_service().get_agent_info(client_agent_id)
    if agent_info is None:
        raise AgentRunError("指定的客户端代理不存在或已吊销。", code="not_found", status=404)
    provider_key = str(payload.get("provider_key") or "").strip()
    if not PROVIDER_KEY_PATTERN.match(provider_key):
        raise AgentRunError("无效的 provider_key。")
    provider = get_provider(provider_key)
    metadata = get_provider_metadata(provider, provider_key) if provider is not None else None
    if metadata is None:
        raise AgentRunError(f"厂商插件 {provider_key} 未安装或未启用。", code="provider_unavailable", status=400)

    allowed_modes = list((metadata.get("auth") or {}).get("modes") or AUTH_MODES)
    default_mode = str((metadata.get("auth") or {}).get("default_mode") or allowed_modes[0])
    auth_mode = str(payload.get("auth_mode") or default_mode).strip()
    if auth_mode not in allowed_modes:
        raise AgentRunError(f"auth_mode 必须是 {', '.join(allowed_modes)} 之一。")
    egress = str(payload.get("egress") or AiMachineAccount.EGRESS_DIRECT).strip()
    if egress not in {AiMachineAccount.EGRESS_DIRECT, AiMachineAccount.EGRESS_VPN}:
        raise AgentRunError("egress 必须是 direct 或 vpn。")
    try:
        max_concurrency = int(payload.get("max_concurrency", 2))
    except (TypeError, ValueError):
        raise AgentRunError("max_concurrency 必须是整数。")
    if max_concurrency < 1 or max_concurrency > 64:
        raise AgentRunError("max_concurrency 必须在 1 到 64 之间。")
    try:
        credentials = validate_credentials(payload.get("credentials"), provider_metadata=metadata)
    except AgentConfigError as exc:
        raise AgentRunError(str(exc)) from exc
    secret_env = _merge_secret_env(
        payload.get("secret_env") if "secret_env" in payload else {},
        existing={},
        allowed_keys=list(metadata.get("secret_env_keys") or []),
    )
    try:
        with transaction.atomic():
            account = AiMachineAccount.objects.create(
                client_agent_id=client_agent_id,
                provider_key=provider_key,
                auth_mode=auth_mode,
                credentials=credentials,
                secret_env_encrypted=encrypt_secret_env(secret_env),
                max_concurrency=max_concurrency,
                egress=egress,
                status=AiMachineAccount.STATUS_UNKNOWN,
            )
    except IntegrityError:
        raise AgentRunError("该构建机已存在该厂商的 AI 账号。", code="conflict", status=409)
    return serialize_machine_account(account)


def update_machine_account(user, account_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    require_plugin_manage(user, "更新构建机 AI 账号")
    account = AiMachineAccount.objects.filter(id=int(account_id)).first()
    if account is None:
        raise AgentRunError("构建机 AI 账号不存在。", code="not_found", status=404)
    provider = get_provider(account.provider_key)
    metadata = get_provider_metadata(provider, account.provider_key) if provider is not None else None

    if "auth_mode" in payload:
        auth_mode = str(payload.get("auth_mode") or "").strip()
        allowed_modes = list((metadata.get("auth") or {}).get("modes") or AUTH_MODES) if metadata else list(AUTH_MODES)
        if auth_mode not in allowed_modes:
            raise AgentRunError(f"auth_mode 必须是 {', '.join(allowed_modes)} 之一。")
        account.auth_mode = auth_mode
    if "egress" in payload:
        egress = str(payload.get("egress") or "").strip()
        if egress not in {AiMachineAccount.EGRESS_DIRECT, AiMachineAccount.EGRESS_VPN}:
            raise AgentRunError("egress 必须是 direct 或 vpn。")
        account.egress = egress
    if "max_concurrency" in payload:
        try:
            max_concurrency = int(payload.get("max_concurrency"))
        except (TypeError, ValueError):
            raise AgentRunError("max_concurrency 必须是整数。")
        if max_concurrency < 1 or max_concurrency > 64:
            raise AgentRunError("max_concurrency 必须在 1 到 64 之间。")
        account.max_concurrency = max_concurrency
    if "credentials" in payload:
        try:
            account.credentials = validate_credentials(payload.get("credentials"), provider_metadata=metadata)
        except AgentConfigError as exc:
            raise AgentRunError(str(exc)) from exc
    if "secret_env" in payload:
        existing_secrets = decrypt_secret_env(account)
        allowed_keys = list(metadata.get("secret_env_keys") or []) if metadata is not None else None
        updated_secrets = _merge_secret_env(payload.get("secret_env"), existing=existing_secrets, allowed_keys=allowed_keys)
        account.secret_env_encrypted = encrypt_secret_env(updated_secrets)
    account.save()
    return serialize_machine_account(account)


def delete_machine_account(user, account_id: int) -> None:
    require_plugin_manage(user, "删除构建机 AI 账号")
    deleted, _ = AiMachineAccount.objects.filter(id=int(account_id)).delete()
    if not deleted:
        raise AgentRunError("构建机 AI 账号不存在。", code="not_found", status=404)


def check_machine_account(user, account_id: int, *, executable: str = "") -> dict[str, Any]:
    require_plugin_manage(user, "检测构建机 AI 账号")
    account = AiMachineAccount.objects.filter(id=int(account_id)).first()
    if account is None:
        raise AgentRunError("构建机 AI 账号不存在。", code="not_found", status=404)
    return run_account_check(account, executable=executable)


def run_account_check(account: AiMachineAccount, *, executable: str = "") -> dict[str, Any]:
    provider = get_provider(account.provider_key)
    if provider is None:
        raise AgentRunError(f"厂商插件 {account.provider_key} 未安装或未启用。", code="provider_unavailable", status=503)
    metadata = get_provider_metadata(provider, account.provider_key)
    agent_info = get_modules_service().get_agent_info(account.client_agent_id)
    if agent_info is None or agent_info.get("status") != "ONLINE":
        account.status = AiMachineAccount.STATUS_ERROR
        account.error = "构建机当前离线。"
        account.checked_at = timezone.now()
        account.save(update_fields=["status", "error", "checked_at", "updated_at"])
        return {"ok": False, "version": "", "error": account.error, "account": serialize_machine_account(account)}

    vpn_info = get_vpn_status(account.client_agent_id) if account.egress == AiMachineAccount.EGRESS_VPN else None
    if account.egress == AiMachineAccount.EGRESS_VPN:
        healthy, reason = is_vpn_healthy(account.client_agent_id)
        if not healthy:
            account.status = AiMachineAccount.STATUS_ERROR
            account.error = reason
            account.checked_at = timezone.now()
            account.save(update_fields=["status", "error", "checked_at", "updated_at"])
            return {
                "ok": False,
                "version": "",
                "error": reason,
                "vpn": vpn_info,
                "account": serialize_machine_account(account),
            }

    resolved_executable = str(executable or metadata.get("default_executable") or account.provider_key).strip()
    env = resolve_account_env(account)
    home_mode = account_home_mode(account)
    transport = ClientAgentTransport(
        account.client_agent_id,
        AI_SANDBOX_WORKSPACE,
        provider_key=account.provider_key,
        cwd_mode="session_sandbox",
        home_mode=home_mode,
    )
    try:
        argv = list(provider.build_version_command(resolved_executable))
        result = transport.check(argv=argv, home=home_mode, env=env, timeout_seconds=20)
    except TransportError as exc:
        account.status = AiMachineAccount.STATUS_ERROR
        account.error = str(exc)
        account.checked_at = timezone.now()
        account.save(update_fields=["status", "error", "checked_at", "updated_at"])
        return {"ok": False, "version": "", "error": str(exc), "vpn": vpn_info, "account": serialize_machine_account(account)}

    stdout = str(result.get("stdout") or "").strip()
    version = stdout.splitlines()[0][:128] if stdout else ""
    ok = bool(result.get("ok"))
    error = "" if ok else str(result.get("error") or result.get("stderr") or "").strip()[-2000:]
    auth_status = None
    if ok:
        from .auth_service import probe_machine_auth_status

        auth_status = probe_machine_auth_status(
            provider=provider,
            metadata=metadata,
            executable=resolved_executable,
            client_agent_id=account.client_agent_id,
            provider_key=account.provider_key,
            env=env,
        )
        if account.auth_mode == "browser_oauth" and auth_status["cli_login"]["supported"] and not auth_status["cli_login"]["logged_in"]:
            ok = False
            error = auth_status["cli_login"].get("error") or "OAuth 尚未登录，请发起远程终端登录。"
    account.status = AiMachineAccount.STATUS_READY if ok else AiMachineAccount.STATUS_ERROR
    account.cli_version = version
    account.error = error
    account.checked_at = timezone.now()
    account.save(update_fields=["status", "cli_version", "error", "checked_at", "updated_at"])
    payload: dict[str, Any] = {
        "ok": ok,
        "version": version,
        "error": error,
        "account": serialize_machine_account(account),
    }
    if auth_status is not None:
        payload["auth_status"] = auth_status
    if vpn_info is not None:
        payload["vpn"] = vpn_info
    return payload


def list_machine_account_models(user, account_id: int, *, executable: str = "") -> dict[str, Any]:
    require_plugin_manage(user, "获取构建机可用模型列表")
    account = AiMachineAccount.objects.filter(id=int(account_id)).first()
    if account is None:
        raise AgentRunError("构建机 AI 账号不存在。", code="not_found", status=404)
    return run_account_list_models(account, executable=executable)


def _clean_discovered_models(raw_models: Any) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_models or []:
        try:
            name = validate_model_name(str(item or ""), "model")
        except AgentConfigError:
            continue
        if name and name not in seen:
            seen.add(name)
            cleaned.append(name)
    return cleaned


def run_account_list_models(account: AiMachineAccount, *, executable: str = "") -> dict[str, Any]:
    provider = get_provider(account.provider_key)
    if provider is None:
        return {"models": [], "source": "none", "error": f"厂商插件 {account.provider_key} 未安装或未启用。"}
    metadata = get_provider_metadata(provider, account.provider_key)
    if not metadata.get("supports_model_override"):
        return {"models": [], "source": "unsupported", "error": ""}
    build_list_cmd = getattr(provider, "build_list_models_command", None)
    parse_output = getattr(provider, "parse_models_output", None)
    has_cli = callable(build_list_cmd) and callable(parse_output)
    build_http_request = getattr(provider, "build_list_models_http_request", None)
    parse_http_response = getattr(provider, "parse_models_http_response", None)
    has_http = callable(build_http_request) and callable(parse_http_response)
    if not has_cli and not has_http:
        return {"models": [], "source": "none", "error": "该厂商插件未提供模型列表探测能力。"}
    agent_info = get_modules_service().get_agent_info(account.client_agent_id)
    if agent_info is None or agent_info.get("status") != "ONLINE":
        return {"models": [], "source": "none", "error": "构建机当前离线。"}
    if account.egress == AiMachineAccount.EGRESS_VPN:
        healthy, reason = is_vpn_healthy(account.client_agent_id)
        if not healthy:
            return {"models": [], "source": "none", "error": reason}

    env = resolve_account_env(account)
    home_mode = account_home_mode(account)
    transport = ClientAgentTransport(
        account.client_agent_id,
        AI_SANDBOX_WORKSPACE,
        provider_key=account.provider_key,
        cwd_mode="session_sandbox",
        home_mode=home_mode,
    )
    errors: list[str] = []

    if has_http:
        http_spec = None
        try:
            http_spec = build_http_request(dict(env))
        except ValueError as exc:
            errors.append(str(exc))
        if isinstance(http_spec, dict) and http_spec.get("url"):
            try:
                http_result = transport.http_get(
                    url=str(http_spec["url"]),
                    headers=dict(http_spec.get("headers") or {}),
                    env=env,
                    timeout_seconds=int(http_spec.get("timeout_seconds") or 15),
                )
            except TransportError as exc:
                errors.append(str(exc))
            else:
                if http_result.get("ok"):
                    cleaned = _clean_discovered_models(parse_http_response(str(http_result.get("body") or "")))
                    if cleaned:
                        account.available_models = cleaned
                        account.save(update_fields=["available_models", "updated_at"])
                        return {"models": cleaned, "source": "api", "error": ""}
                    errors.append("模型列表接口未返回可用模型。")
                else:
                    detail = str(http_result.get("error") or "").strip()[-500:]
                    errors.append(detail or "构建机查询模型列表接口失败。")

    if has_cli:
        resolved_executable = str(executable or metadata.get("default_executable") or account.provider_key).strip()
        argv = build_list_cmd(resolved_executable)
        if not argv:
            errors.append("该厂商插件未返回模型列表命令。")
        else:
            try:
                result = transport.check(argv=list(argv), home=home_mode, env=env, timeout_seconds=30)
            except TransportError as exc:
                errors.append(str(exc))
            else:
                if not result.get("ok"):
                    detail = str(result.get("error") or result.get("stderr") or "").strip()[-500:]
                    errors.append(detail or "CLI 查询模型列表失败。")
                else:
                    cleaned = _clean_discovered_models(
                        parse_output(str(result.get("stdout") or ""), str(result.get("stderr") or ""))
                    )
                    if cleaned:
                        account.available_models = cleaned
                        account.save(update_fields=["available_models", "updated_at"])
                        return {"models": cleaned, "source": "cli", "error": ""}
                    errors.append("CLI 未返回可用模型列表。")

    return {"models": [], "source": "none", "error": errors[0] if errors else "未查询到可用模型列表。"}
