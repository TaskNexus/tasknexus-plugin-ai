from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from django.core.cache import cache
from rest_framework.exceptions import PermissionDenied

from config.permissions import check_platform_permission
from plugin_system.sdk.services import get_service

from ..config_schema import AgentConfigError, ResolvedAgent, get_execution_config, resolve_global_agent
from ..providers import extract_generic_auth_hints, sanitize_auth_url, strip_ansi
from ..runners import MODE_REMOTE_RUNNER, TransportError, get_transport, resolve_runner_config
from .runtime import AgentRunError, _execution_target_for_runner

logger = logging.getLogger("django")

AUTH_SESSION_CACHE_PREFIX = "tasknexus:ai:auth_session:"
AUTH_SESSION_CACHE_TTL_SECONDS = 720
AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS = 300
AUTH_SESSION_MAX_OUTPUT_CHARS = 256 * 1024
AUTH_SESSION_MAX_INPUT_BYTES = 4096


def _require_plugin_manage(user, action_label: str) -> None:
    try:
        check_platform_permission(user, "platform.plugin_manage")
    except PermissionDenied:
        raise AgentRunError(f"{action_label}需要插件管理权限。", code="forbidden", status=403)


def _vpn_status_snapshot() -> dict[str, Any] | None:
    vpn_service = get_service("vpn.egress")
    if vpn_service is None:
        return None
    raw_status = vpn_service.status()
    return {
        "ready": bool(raw_status.get("enabled")) and bool(raw_status.get("ready")),
        "node": str(raw_status.get("node") or ""),
        "delay_ms": raw_status.get("delay_ms"),
        "error": str(raw_status.get("error") or ""),
    }


def _resolve_runner_and_vpn(execution: dict[str, Any], runner_key: str) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    run_target = _execution_target_for_runner(runner_key)
    runner_meta: dict[str, Any] = {"key": runner_key, "label": "默认直连", "vpn": False}
    vpn_info: dict[str, Any] | None = None
    if execution.get("mode") == MODE_REMOTE_RUNNER:
        resolved = resolve_runner_config(execution, run_target)
        runner_meta = {
            "key": resolved["key"],
            "label": resolved["label"],
            "vpn": bool(resolved.get("vpn")),
        }
        if runner_meta["vpn"]:
            vpn_info = _vpn_status_snapshot()
    return run_target, runner_meta, vpn_info


def _session_cache_key(session_id: str) -> str:
    return f"{AUTH_SESSION_CACHE_PREFIX}{session_id}"


def probe_agent_auth_status(agent: ResolvedAgent, execution: dict[str, Any]) -> dict[str, Any]:
    secret_keys = list(agent.metadata.get("secret_env_keys") or [])
    api_key_configured = any(bool(str(agent.env.get(key) or "").strip()) for key in secret_keys)
    adc_enabled = str(agent.env.get("AGY_ADC_AUTH") or "").strip().lower() in ("1", "true", "yes", "on")
    build_status_cmd = getattr(agent.provider, "build_auth_status_command", None) if agent.provider is not None else None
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
    argv = build_status_cmd(agent.executable)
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
    run_target = _execution_target_for_runner(agent.runner)
    try:
        result = get_transport(execution, run_target).check(
            argv=list(argv),
            home=agent.home_dir,
            env=agent.env,
            timeout_seconds=15,
        )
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
                "error": f"Runner 不可用：{exc}",
            },
        }
    except Exception as exc:
        logger.exception("AI agent auth status probe failed: %s", agent.id)
        return {
            "api_key_configured": api_key_configured,
            "adc_enabled": adc_enabled,
            "cli_login": {
                "supported": True,
                "logged_in": False,
                "auth_method": "unknown",
                "account": "",
                "detail": "",
                "error": str(exc),
            },
        }
    parse_status = getattr(agent.provider, "parse_auth_status", None)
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
    def check_runner_health(self, user, runner_key: str = "") -> dict[str, Any]:
        _require_plugin_manage(user, "检测 Runner 连通性")
        clean_key = str(runner_key or "").strip()
        execution = get_execution_config(include_secrets=True)
        try:
            run_target, runner_meta, vpn_info = _resolve_runner_and_vpn(execution, clean_key)
        except TransportError as exc:
            return {
                "ok": False,
                "runner": {"key": clean_key, "label": clean_key or "默认直连", "vpn": False},
                "status": "error",
                "version": "",
                "active_runs": 0,
                "max_concurrency": 0,
                "latency_ms": None,
                "error": str(exc),
            }
        started = time.monotonic()
        try:
            health = get_transport(execution, run_target).health()
            latency_ms = int(round((time.monotonic() - started) * 1000))
        except TransportError as exc:
            payload: dict[str, Any] = {
                "ok": False,
                "runner": runner_meta,
                "status": "error",
                "version": "",
                "active_runs": 0,
                "max_concurrency": 0,
                "latency_ms": None,
                "error": str(exc),
            }
            if vpn_info is not None:
                payload["vpn"] = vpn_info
            return payload
        payload = {
            "ok": str(health.get("status") or "") == "ok",
            "runner": runner_meta,
            "status": str(health.get("status") or "unknown"),
            "version": str(health.get("version") or ""),
            "active_runs": int(health.get("active_runs") or 0),
            "max_concurrency": int(health.get("max_concurrency") or 0),
            "latency_ms": latency_ms,
            "error": "",
        }
        if vpn_info is not None:
            payload["vpn"] = vpn_info
        return payload

    def get_agent_auth_status(self, user, agent_id: str) -> dict[str, Any]:
        _require_plugin_manage(user, "查询 Agent 登录状态")
        try:
            agent = resolve_global_agent(agent_id)
        except AgentConfigError as exc:
            raise AgentRunError(str(exc), code="not_found", status=404)
        if agent.provider is None:
            raise AgentRunError(agent.unavailable_reason, code="provider_unavailable", status=503)
        execution = get_execution_config(include_secrets=True)
        try:
            _, runner_meta, vpn_info = _resolve_runner_and_vpn(execution, agent.runner)
        except TransportError as exc:
            raise AgentRunError(f"Runner 不可用：{exc}", code="runner_unavailable", status=503)
        status_payload = probe_agent_auth_status(agent, execution)
        status_payload["agent_id"] = agent.id
        status_payload["home_dir"] = agent.home_dir
        status_payload["runner"] = runner_meta
        if vpn_info is not None:
            status_payload["vpn"] = vpn_info
        return status_payload

    def logout_agent(self, user, agent_id: str) -> dict[str, Any]:
        _require_plugin_manage(user, "退出 Agent 登录")
        try:
            agent = resolve_global_agent(agent_id)
        except AgentConfigError as exc:
            raise AgentRunError(str(exc), code="not_found", status=404)
        if agent.provider is None:
            raise AgentRunError(agent.unavailable_reason, code="provider_unavailable", status=503)
        build_logout = getattr(agent.provider, "build_auth_logout_command", None)
        if not callable(build_logout):
            raise AgentRunError("该厂商插件暂不支持退出登录命令。")
        argv = build_logout(agent.executable)
        if not argv:
            raise AgentRunError("该厂商插件暂不支持退出登录命令。")
        execution = get_execution_config(include_secrets=True)
        run_target = _execution_target_for_runner(agent.runner)
        try:
            result = get_transport(execution, run_target).check(
                argv=list(argv),
                home=agent.home_dir,
                env=agent.env,
                timeout_seconds=20,
            )
        except TransportError as exc:
            raise AgentRunError(f"Runner 不可用：{exc}", code="runner_unavailable", status=503)
        ok = bool(result.get("ok"))
        message = strip_ansi(result.get("stdout") or "").strip()
        error = "" if ok else (strip_ansi(result.get("stderr") or result.get("error") or "").strip() or "退出登录失败。")
        return {"ok": ok, "message": message, "error": error}

    def start_auth_login(self, user, agent_id: str, login_options: dict[str, Any] | None = None) -> dict[str, Any]:
        _require_plugin_manage(user, "发起 Agent 浏览器登录")
        try:
            agent = resolve_global_agent(agent_id)
        except AgentConfigError as exc:
            raise AgentRunError(str(exc), code="not_found", status=404)
        if agent.provider is None:
            raise AgentRunError(agent.unavailable_reason, code="provider_unavailable", status=503)
        build_login = getattr(agent.provider, "build_auth_login_command", None)
        if not callable(build_login):
            raise AgentRunError(f"厂商 {agent.metadata.get('display_name') or agent.provider_key} 暂不支持浏览器登录。")
        execution = get_execution_config(include_secrets=True)
        try:
            run_target, runner_meta, vpn_info = _resolve_runner_and_vpn(execution, agent.runner)
        except TransportError as exc:
            raise AgentRunError(f"Runner 不可用：{exc}", code="runner_unavailable", status=503)
        if runner_meta.get("vpn") and vpn_info is not None and not vpn_info.get("ready"):
            raise AgentRunError("VPN 出口不可用，请在系统设置 → VPN 查看。", code="vpn_unavailable", status=503)

        options_dict = login_options if isinstance(login_options, dict) else {}
        try:
            command_spec = build_login(agent.executable, options_dict)
        except ValueError as exc:
            raise AgentRunError(str(exc))
        if not isinstance(command_spec, dict) or not command_spec.get("argv"):
            raise AgentRunError("厂商登录命令配置无效。")

        argv = [str(item) for item in command_spec["argv"]]
        use_pty = bool(command_spec.get("use_pty", True))
        flow = str(
            command_spec.get("flow")
            or ((agent.metadata.get("auth") or {}).get("browser_login") or {}).get("flow")
            or "browser_code"
        )
        merged_env = {key: value for key, value in agent.env.items() if key != "BROWSER"}
        extra_env = command_spec.get("env")
        if isinstance(extra_env, dict):
            for key, value in extra_env.items():
                if str(key) != "BROWSER":
                    merged_env[str(key)] = str(value)

        session_id = f"auth-{uuid.uuid4().hex[:20]}"
        try:
            started = get_transport(execution, run_target).start_auth_session(
                session_id=session_id,
                argv=argv,
                home=agent.home_dir,
                env=merged_env,
                timeout_seconds=AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS,
                use_pty=use_pty,
            )
        except TransportError as exc:
            status_code = exc.status_code if exc.status_code in (400, 409, 429) else 503
            code = "conflict" if status_code == 409 else ("concurrency_limit" if status_code == 429 else "runner_unavailable")
            raise AgentRunError(str(exc), code=code, status=status_code)

        session_state = {
            "session_id": session_id,
            "user_id": user.id,
            "agent_id": agent.id,
            "provider_key": agent.provider_key,
            "runner_target": run_target,
            "runner_meta": runner_meta,
            "home_dir": agent.home_dir,
            "flow": flow,
            "output_text": "",
            "runner_offset": 0,
            "created_at": time.time(),
        }
        cache.set(_session_cache_key(session_id), session_state, timeout=AUTH_SESSION_CACHE_TTL_SECONDS)
        payload: dict[str, Any] = {
            "session_id": session_id,
            "agent_id": agent.id,
            "provider": agent.provider_key,
            "flow": flow,
            "status": str(started.get("status") or "running"),
            "home_dir": agent.home_dir,
            "runner": runner_meta,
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
        _require_plugin_manage(user, "查询登录会话状态")
        state = self._load_owned_session(user, session_id)
        execution = get_execution_config(include_secrets=True)
        try:
            snap = get_transport(execution, state["runner_target"]).poll_auth_session(
                state["session_id"],
                offset=int(state.get("runner_offset") or 0),
            )
        except TransportError as exc:
            status_code = exc.status_code if exc.status_code in (400, 404) else 503
            code = "not_found" if status_code == 404 else "runner_unavailable"
            raise AgentRunError(str(exc), code=code, status=status_code)

        new_chunk = str(snap.get("output_chunk") or "")
        next_runner_offset = int(snap.get("next_offset") or state.get("runner_offset") or 0)
        full_output = str(state.get("output_text") or "") + new_chunk
        if len(full_output) > AUTH_SESSION_MAX_OUTPUT_CHARS:
            full_output = full_output[-AUTH_SESSION_MAX_OUTPUT_CHARS:]
        state["output_text"] = full_output
        state["runner_offset"] = next_runner_offset
        cache.set(_session_cache_key(state["session_id"]), state, timeout=AUTH_SESSION_CACHE_TTL_SECONDS)

        cleaned_output = strip_ansi(full_output)
        client_offset = max(0, int(offset or 0))
        client_chunk = cleaned_output[client_offset:]

        agent = None
        try:
            agent = resolve_global_agent(state["agent_id"])
        except AgentConfigError:
            agent = None

        hints = extract_generic_auth_hints(cleaned_output)
        parse_output = getattr(agent.provider, "parse_auth_output", None) if (agent and agent.provider) else None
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
            "agent_id": state["agent_id"],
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
        if session_status == "succeeded" and agent is not None and agent.provider is not None:
            payload["auth_status"] = probe_agent_auth_status(agent, execution)
        return payload

    def send_auth_login_input(self, user, session_id: str, data: str) -> dict[str, Any]:
        _require_plugin_manage(user, "提交登录输入")
        state = self._load_owned_session(user, session_id)
        if not isinstance(data, str) or "\x00" in data:
            raise AgentRunError("输入内容不合法。")
        if len(data.encode("utf-8")) > AUTH_SESSION_MAX_INPUT_BYTES:
            raise AgentRunError(f"输入内容不能超过 {AUTH_SESSION_MAX_INPUT_BYTES} 字节。")
        execution = get_execution_config(include_secrets=True)
        try:
            return get_transport(execution, state["runner_target"]).send_auth_input(state["session_id"], data=data)
        except TransportError as exc:
            status_code = exc.status_code if exc.status_code in (400, 404, 409) else 503
            raise AgentRunError(str(exc), code="invalid" if status_code < 500 else "runner_unavailable", status=status_code)

    def cancel_auth_login(self, user, session_id: str) -> dict[str, Any]:
        _require_plugin_manage(user, "取消登录会话")
        state = self._load_owned_session(user, session_id)
        execution = get_execution_config(include_secrets=True)
        try:
            cancelled = get_transport(execution, state["runner_target"]).cancel_auth_session(state["session_id"])
        except TransportError as exc:
            raise AgentRunError(str(exc), code="runner_unavailable", status=503)
        return {"cancelled": bool(cancelled)}


auth_service = AgentAuthService()
