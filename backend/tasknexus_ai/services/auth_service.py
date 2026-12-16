from __future__ import annotations

import logging
import time
from typing import Any
import uuid

from django.core.cache import cache
from django.utils import timezone

from ..config_schema import AgentConfigError, resolve_global_agent
from ..models import AiMachineAccount
from ..providers import extract_generic_auth_hints, get_provider, get_provider_metadata, sanitize_auth_url, strip_ansi
from ..runners import ClientAgentTransport, TransportError
from .errors import AgentRunError
from .machine_accounts import (
    AI_SANDBOX_WORKSPACE,
    get_vpn_status,
    is_vpn_healthy,
    require_plugin_manage,
    resolve_account_env,
)

logger = logging.getLogger("django")

AUTH_SESSION_CACHE_PREFIX = "tasknexus:ai:auth_session:"
AUTH_SESSION_CACHE_TTL_SECONDS = 720
AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS = 300
AUTH_SESSION_MAX_OUTPUT_CHARS = 256 * 1024
AUTH_SESSION_MAX_INPUT_BYTES = 4096


def _session_cache_key(session_id: str) -> str:
    return f"{AUTH_SESSION_CACHE_PREFIX}{session_id}"


def _parse_client_agent_id(raw: Any) -> int:
    try:
        agent_id = int(raw)
    except (TypeError, ValueError):
        raise AgentRunError("必须指定目标构建机 client_agent_id。")
    if agent_id <= 0:
        raise AgentRunError("必须指定目标构建机 client_agent_id。")
    return agent_id


def _resolve_auth_target(
    *,
    client_agent_id: Any,
    provider_key: str = "",
    agent_id: str = "",
) -> tuple[int, str, Any, dict[str, Any], str, AiMachineAccount | None]:
    resolved_agent_id = _parse_client_agent_id(client_agent_id)
    resolved_provider_key = str(provider_key or "").strip()
    executable = ""
    if str(agent_id or "").strip():
        try:
            agent = resolve_global_agent(str(agent_id).strip())
        except AgentConfigError as exc:
            raise AgentRunError(str(exc), code="not_found", status=404)
        resolved_provider_key = resolved_provider_key or agent.provider_key
        executable = agent.executable
    if not resolved_provider_key:
        raise AgentRunError("缺少厂商标识 provider。")
    provider = get_provider(resolved_provider_key)
    if provider is None:
        raise AgentRunError(f"厂商插件 {resolved_provider_key} 未安装或未启用。", code="provider_unavailable", status=503)
    metadata = get_provider_metadata(provider, resolved_provider_key)
    executable = executable or str(metadata.get("default_executable") or resolved_provider_key)
    account = AiMachineAccount.objects.filter(
        client_agent_id=resolved_agent_id,
        provider_key=resolved_provider_key,
    ).first()
    return resolved_agent_id, resolved_provider_key, provider, metadata, executable, account


def probe_machine_auth_status(
    *,
    provider: Any,
    metadata: dict[str, Any],
    executable: str,
    client_agent_id: int,
    provider_key: str,
    env: dict[str, str],
) -> dict[str, Any]:
    secret_keys = list(metadata.get("secret_env_keys") or [])
    api_key_configured = any(bool(str(env.get(key) or "").strip()) for key in secret_keys)
    adc_enabled = str(env.get("AGY_ADC_AUTH") or "").strip().lower() in ("1", "true", "yes", "on")
    build_status_cmd = getattr(provider, "build_auth_status_command", None)
    if not callable(build_status_cmd):
        return {
            "api_key_configured": api_key_configured,
            "adc_enabled": adc_enabled,
            "cli_login": {
                "supported": False,
                "logged_in": False,
                "auth_method": "api_key" if api_key_configured else "none",
                "account": "",
                "detail": "",
                "error": "",
            },
        }
    argv = build_status_cmd(executable)
    if not argv:
        return {
            "api_key_configured": api_key_configured,
            "adc_enabled": adc_enabled,
            "cli_login": {
                "supported": False,
                "logged_in": False,
                "auth_method": "api_key" if api_key_configured else "none",
                "account": "",
                "detail": "",
                "error": "",
            },
        }
    transport = ClientAgentTransport(
        client_agent_id,
        AI_SANDBOX_WORKSPACE,
        provider_key=provider_key,
        cwd_mode="session_sandbox",
        home_mode="provider_auth",
    )
    try:
        result = transport.check(argv=list(argv), home="provider_auth", env=env, timeout_seconds=15)
    except TransportError as exc:
        return {
            "api_key_configured": api_key_configured,
            "adc_enabled": adc_enabled,
            "cli_login": {
                "supported": True,
                "logged_in": False,
                "auth_method": "unknown",
                "account": "",
                "detail": "",
                "error": f"构建机不可用：{exc}",
            },
        }
    parse_status = getattr(provider, "parse_auth_status", None)
    return_code = result.get("return_code")
    stdout = str(result.get("stdout") or "")
    stderr = str(result.get("stderr") or "")
    if callable(parse_status):
        parsed = parse_status(return_code if return_code is not None else -1, stdout, stderr) or {}
    else:
        parsed = {
            "logged_in": bool(result.get("ok")),
            "auth_method": "browser_oauth" if result.get("ok") else "none",
            "account": "",
            "detail": strip_ansi(stdout or stderr).strip()[:300],
            "error": "" if result.get("ok") else str(result.get("error") or ""),
        }
    return {
        "api_key_configured": api_key_configured,
        "adc_enabled": adc_enabled,
        "cli_login": {
            "supported": True,
            "logged_in": bool(parsed.get("logged_in")),
            "auth_method": str(parsed.get("auth_method") or ("browser_oauth" if parsed.get("logged_in") else "none")),
            "account": str(parsed.get("account") or ""),
            "detail": str(parsed.get("detail") or ""),
            "error": str(parsed.get("error") or ""),
        },
    }


class AgentAuthService:
    def get_agent_auth_status(
        self,
        user,
        *,
        client_agent_id: Any,
        provider_key: str = "",
        agent_id: str = "",
    ) -> dict[str, Any]:
        require_plugin_manage(user, "查询登录状态")
        resolved_agent_id, resolved_provider, provider, metadata, executable, account = _resolve_auth_target(
            client_agent_id=client_agent_id,
            provider_key=provider_key,
            agent_id=agent_id,
        )
        env = resolve_account_env(account) if account is not None else {}
        vpn_info = get_vpn_status(resolved_agent_id) if (account and account.egress == AiMachineAccount.EGRESS_VPN) else None
        payload = probe_machine_auth_status(
            provider=provider,
            metadata=metadata,
            executable=executable,
            client_agent_id=resolved_agent_id,
            provider_key=resolved_provider,
            env=env,
        )
        payload["client_agent_id"] = resolved_agent_id
        payload["provider"] = resolved_provider
        payload["home_dir"] = f"~/.tasknexus/ai-auth/{resolved_provider}"
        if vpn_info is not None:
            payload["vpn"] = vpn_info
        return payload

    def logout_agent(
        self,
        user,
        *,
        client_agent_id: Any,
        provider_key: str = "",
        agent_id: str = "",
    ) -> dict[str, Any]:
        require_plugin_manage(user, "退出登录")
        resolved_agent_id, resolved_provider, provider, _metadata, executable, account = _resolve_auth_target(
            client_agent_id=client_agent_id,
            provider_key=provider_key,
            agent_id=agent_id,
        )
        build_logout = getattr(provider, "build_auth_logout_command", None)
        if not callable(build_logout):
            raise AgentRunError("该厂商插件暂不支持退出登录命令。")
        argv = build_logout(executable)
        if not argv:
            raise AgentRunError("该厂商插件暂不支持退出登录命令。")
        env = resolve_account_env(account) if account is not None else {}
        transport = ClientAgentTransport(
            resolved_agent_id,
            AI_SANDBOX_WORKSPACE,
            provider_key=resolved_provider,
            cwd_mode="session_sandbox",
            home_mode="provider_auth",
        )
        try:
            result = transport.check(argv=list(argv), home="provider_auth", env=env, timeout_seconds=20)
        except TransportError as exc:
            raise AgentRunError(f"构建机不可用：{exc}", code="agent_unavailable", status=503)
        ok = bool(result.get("ok"))
        if ok and account is not None:
            account.status = AiMachineAccount.STATUS_UNKNOWN
            account.error = ""
            account.save(update_fields=["status", "error", "updated_at"])
        message = strip_ansi(result.get("stdout") or "").strip()
        error = "" if ok else (strip_ansi(result.get("stderr") or result.get("error") or "").strip() or "退出登录失败。")
        return {"ok": ok, "message": message, "error": error}

    def start_auth_login(
        self,
        user,
        *,
        client_agent_id: Any,
        provider_key: str = "",
        agent_id: str = "",
        login_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        require_plugin_manage(user, "发起远程终端登录")
        resolved_agent_id, resolved_provider, provider, metadata, executable, account = _resolve_auth_target(
            client_agent_id=client_agent_id,
            provider_key=provider_key,
            agent_id=agent_id,
        )
        build_login = getattr(provider, "build_auth_login_command", None)
        if not callable(build_login):
            raise AgentRunError(f"厂商 {metadata.get('display_name') or resolved_provider} 暂不支持远程终端登录。")
        vpn_info = None
        if account is not None and account.egress == AiMachineAccount.EGRESS_VPN:
            healthy, reason = is_vpn_healthy(resolved_agent_id)
            if not healthy:
                raise AgentRunError(reason, code="vpn_unavailable", status=503)
            vpn_info = get_vpn_status(resolved_agent_id)

        try:
            command_spec = build_login(executable, login_options or {})
        except ValueError as exc:
            raise AgentRunError(str(exc))
        if not isinstance(command_spec, dict) or not command_spec.get("argv"):
            raise AgentRunError("厂商登录命令配置无效。")

        argv = [str(item) for item in command_spec["argv"]]
        use_pty = bool(command_spec.get("use_pty", True))
        flow = str(
            command_spec.get("flow")
            or ((metadata.get("auth") or {}).get("browser_login") or {}).get("flow")
            or "browser_code"
        )
        merged_env = resolve_account_env(account) if account is not None else {}
        merged_env.pop("BROWSER", None)
        for key, value in (command_spec.get("env") or {}).items():
            if str(key) != "BROWSER":
                merged_env[str(key)] = str(value)

        session_id = f"auth-{uuid.uuid4().hex[:20]}"
        transport = ClientAgentTransport(
            resolved_agent_id,
            AI_SANDBOX_WORKSPACE,
            provider_key=resolved_provider,
            cwd_mode="session_sandbox",
            home_mode="provider_auth",
        )
        try:
            started = transport.start_auth_session(
                session_id=session_id,
                argv=argv,
                home="provider_auth",
                env=merged_env,
                timeout_seconds=AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS,
                use_pty=use_pty,
            )
        except TransportError as exc:
            status_code = exc.status_code if exc.status_code in (400, 404, 409) else 503
            code = "conflict" if status_code == 409 else ("not_found" if status_code == 404 else "agent_unavailable")
            raise AgentRunError(str(exc), code=code, status=status_code)

        session_state = {
            "session_id": session_id,
            "user_id": user.id,
            "client_agent_id": resolved_agent_id,
            "provider_key": resolved_provider,
            "executable": executable,
            "flow": flow,
            "output_text": "",
            "agent_offset": 0,
            "created_at": time.time(),
        }
        cache.set(_session_cache_key(session_id), session_state, timeout=AUTH_SESSION_CACHE_TTL_SECONDS)
        payload: dict[str, Any] = {
            "session_id": session_id,
            "client_agent_id": resolved_agent_id,
            "provider": resolved_provider,
            "flow": flow,
            "status": str(started.get("status") or "running"),
            "home_dir": f"~/.tasknexus/ai-auth/{resolved_provider}",
        }
        if vpn_info is not None:
            payload["vpn"] = vpn_info
        return payload

    def _load_owned_session(self, user, session_id: str) -> dict[str, Any]:
        clean_id = str(session_id or "").strip()
        if not clean_id:
            raise AgentRunError("session_id 不能为空。")
        state = cache.get(_session_cache_key(clean_id))
        if not isinstance(state, dict):
            raise AgentRunError("登录会话不存在或已过期。", code="not_found", status=404)
        if state.get("user_id") != user.id:
            raise AgentRunError("无权访问该登录会话。", code="forbidden", status=403)
        return state

    def poll_auth_login(self, user, session_id: str, offset: int = 0) -> dict[str, Any]:
        require_plugin_manage(user, "查询登录会话状态")
        state = self._load_owned_session(user, session_id)
        transport = ClientAgentTransport(
            state["client_agent_id"],
            AI_SANDBOX_WORKSPACE,
            provider_key=state["provider_key"],
            home_mode="provider_auth",
        )
        try:
            snap = transport.poll_auth_session(state["session_id"], offset=int(state.get("agent_offset") or 0))
        except TransportError as exc:
            status_code = exc.status_code if exc.status_code in (400, 404) else 503
            code = "not_found" if status_code == 404 else "agent_unavailable"
            raise AgentRunError(str(exc), code=code, status=status_code)

        new_chunk = str(snap.get("output_chunk") or "")
        next_agent_offset = int(snap.get("next_offset") or state.get("agent_offset") or 0)
        full_output = str(state.get("output_text") or "") + new_chunk
        if len(full_output) > AUTH_SESSION_MAX_OUTPUT_CHARS:
            full_output = full_output[-AUTH_SESSION_MAX_OUTPUT_CHARS:]
        state["output_text"] = full_output
        state["agent_offset"] = next_agent_offset
        cache.set(_session_cache_key(state["session_id"]), state, timeout=AUTH_SESSION_CACHE_TTL_SECONDS)

        cleaned_output = strip_ansi(full_output)
        client_offset = max(0, int(offset or 0))
        client_chunk = cleaned_output[client_offset:]

        provider = get_provider(state["provider_key"])
        hints = extract_generic_auth_hints(cleaned_output)
        parse_output = getattr(provider, "parse_auth_output", None) if provider is not None else None
        if callable(parse_output):
            custom = parse_output(cleaned_output) or {}
            if isinstance(custom, dict):
                if custom.get("auth_url"):
                    hints["auth_url"] = custom["auth_url"]
                if custom.get("user_code"):
                    hints["user_code"] = str(custom["user_code"])
                if "needs_input" in custom:
                    hints["needs_input"] = bool(custom["needs_input"])
                if custom.get("input_prompt"):
                    hints["input_prompt"] = str(custom["input_prompt"])
                if custom.get("hint"):
                    hints["hint"] = str(custom["hint"])
        hints["auth_url"] = sanitize_auth_url(hints.get("auth_url"))

        session_status = str(snap.get("status") or "running")
        payload: dict[str, Any] = {
            "session_id": state["session_id"],
            "client_agent_id": state["client_agent_id"],
            "provider": state["provider_key"],
            "flow": state["flow"],
            "status": session_status,
            "return_code": snap.get("return_code"),
            "error": str(snap.get("error") or ""),
            "output_chunk": client_chunk,
            "next_offset": len(cleaned_output),
            "auth_url": hints["auth_url"],
            "user_code": hints["user_code"],
            "needs_input": bool(hints["needs_input"]),
            "input_prompt": hints["input_prompt"],
            "hint": hints["hint"],
        }
        if session_status == "succeeded" and provider is not None:
            account = AiMachineAccount.objects.filter(
                client_agent_id=state["client_agent_id"],
                provider_key=state["provider_key"],
            ).first()
            env = resolve_account_env(account) if account is not None else {}
            metadata = get_provider_metadata(provider, state["provider_key"])
            payload["auth_status"] = probe_machine_auth_status(
                provider=provider,
                metadata=metadata,
                executable=state["executable"],
                client_agent_id=state["client_agent_id"],
                provider_key=state["provider_key"],
                env=env,
            )
            if account is not None and payload["auth_status"]["cli_login"]["logged_in"]:
                account.status = AiMachineAccount.STATUS_READY
                account.error = ""
                account.checked_at = timezone.now()
                account.save(update_fields=["status", "error", "checked_at", "updated_at"])
        return payload

    def send_auth_login_input(self, user, session_id: str, data: str) -> dict[str, Any]:
        require_plugin_manage(user, "提交登录输入")
        state = self._load_owned_session(user, session_id)
        if not isinstance(data, str) or "\x00" in data:
            raise AgentRunError("输入内容不合法。")
        if len(data.encode("utf-8")) > AUTH_SESSION_MAX_INPUT_BYTES:
            raise AgentRunError(f"输入内容不能超过 {AUTH_SESSION_MAX_INPUT_BYTES} 字节。")
        transport = ClientAgentTransport(state["client_agent_id"], AI_SANDBOX_WORKSPACE, provider_key=state["provider_key"])
        try:
            return transport.send_auth_input(state["session_id"], data=data)
        except TransportError as exc:
            status_code = exc.status_code if exc.status_code in (400, 404, 409) else 503
            raise AgentRunError(str(exc), code="invalid" if status_code < 500 else "agent_unavailable", status=status_code)

    def cancel_auth_login(self, user, session_id: str) -> dict[str, Any]:
        require_plugin_manage(user, "取消登录会话")
        state = self._load_owned_session(user, session_id)
        transport = ClientAgentTransport(state["client_agent_id"], AI_SANDBOX_WORKSPACE, provider_key=state["provider_key"])
        try:
            cancelled = transport.cancel_auth_session(state["session_id"])
        except TransportError as exc:
            raise AgentRunError(str(exc), code="agent_unavailable", status=503)
        return {"cancelled": bool(cancelled)}


auth_service = AgentAuthService()
