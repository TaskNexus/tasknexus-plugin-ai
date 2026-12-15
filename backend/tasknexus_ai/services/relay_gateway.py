from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, AsyncIterator
from urllib.parse import parse_qsl, urlencode

import httpx
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.db.models import Avg, Count, F, Q, Sum
from django.http import JsonResponse, StreamingHttpResponse
from django.utils import timezone
from plugin_system.sdk.services import get_service
from plugin_system.sdk.tasks import get_site_url
from rest_framework.exceptions import APIException
from rest_framework.request import Request
from users.authentication import PersonalAccessTokenAuthentication

from ..config_schema import (
    AgentConfigError,
    ResolvedAgent,
    get_execution_config,
    get_project_default_agent_id,
    list_project_agents,
    resolve_project_agent,
    validate_model_name,
)
from ..events import get_redis_url
from ..models import AiGatewayUsageLog, AiVirtualKey
from .relay_specs import PROVIDER_RELAY_SPECS, RelaySpec, resolve_relay_spec
from .runtime import AgentRunError, _check_permission, _get_project

logger = logging.getLogger("django")

VIRTUAL_KEY_PREFIX = "sk-tn-"
PAT_TOKEN_PREFIX = "tnpat_"
VK_CACHE_TTL_SECONDS = 60
VK_CACHE_PREFIX = "tasknexus:ai:vk:"
VK_RPM_PREFIX = "tasknexus:ai:vk_rpm:"
MAX_NON_STREAM_CAPTURE_BYTES = 512 * 1024
MAX_ERROR_SNIPPET_CHARS = 500
MAX_SSE_LINE_CHARS = 2 * 1024 * 1024

HOP_BY_HOP_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "accept-encoding",
        "cookie",
        "x-tasknexus-project-id",
    }
)
STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "content-encoding",
        "content-type",
        "cache-control",
        "x-accel-buffering",
        "set-cookie",
    }
)

_HTTPX_POOL_BY_LOOP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, httpx.AsyncClient]] = (
    weakref.WeakKeyDictionary()
)
_LOCAL_RPM_LOCK = threading.Lock()
_LOCAL_RPM_WINDOWS: dict[int, deque[float]] = {}


class GatewayError(Exception):
    def __init__(self, status: int, message: str, code: str = "gateway_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code

    def to_response(self) -> JsonResponse:
        return JsonResponse(
            {
                "error": {
                    "message": self.message,
                    "type": self.code,
                    "code": self.code,
                }
            },
            status=self.status,
        )


@dataclass
class GatewayAuthContext:
    auth_source: str
    user_id: int | None
    project_id: int
    virtual_key_id: int | None
    virtual_key_hash: str
    bound_agent_id: str
    allowed_models: list[str]
    has_token_budget: bool


def _vk_cache_key(key_hash: str) -> str:
    return f"{VK_CACHE_PREFIX}{key_hash}"


def _hash_token(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.utc)
    return parsed


def _get_httpx_client(proxy_url: str) -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    clients = _HTTPX_POOL_BY_LOOP.get(loop)
    if clients is None:
        clients = {}
        _HTTPX_POOL_BY_LOOP[loop] = clients
    key = proxy_url or ""
    client = clients.get(key)
    if client is None or client.is_closed:
        kwargs: dict[str, Any] = {
            "limits": httpx.Limits(max_connections=100, max_keepalive_connections=20),
            "timeout": httpx.Timeout(connect=30.0, read=600.0, write=120.0, pool=30.0),
            "follow_redirects": False,
            "trust_env": False,
        }
        if key:
            kwargs["proxy"] = key
        client = httpx.AsyncClient(**kwargs)
        clients[key] = client
    return client


def _user_summary(user) -> dict[str, Any] | None:
    if user is None:
        return None
    full_name = (getattr(user, "get_full_name", lambda: "")() or "").strip()
    return {
        "id": user.id,
        "username": user.username,
        "display_name": full_name or user.username,
    }


def serialize_virtual_key(item: AiVirtualKey) -> dict[str, Any]:
    now_dt = timezone.now()
    if item.revoked_at is not None:
        key_status = "revoked"
    elif item.expires_at is not None and item.expires_at <= now_dt:
        key_status = "expired"
    else:
        key_status = "active"
    return {
        "id": item.id,
        "name": item.name,
        "key_prefix": item.key_prefix,
        "key_type": item.key_type,
        "project_id": item.project_id,
        "agent_id": item.agent_id,
        "allowed_models": list(item.allowed_models or []),
        "rpm_limit": item.rpm_limit,
        "max_total_tokens": item.max_total_tokens,
        "used_total_tokens": item.used_total_tokens,
        "expires_at": item.expires_at.isoformat() if item.expires_at else None,
        "revoked_at": item.revoked_at.isoformat() if item.revoked_at else None,
        "last_used_at": item.last_used_at.isoformat() if item.last_used_at else None,
        "status": key_status,
        "created_by": _user_summary(item.user),
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
    }


def _check_rpm_limit_sync(virtual_key_id: int, rpm_limit: int) -> bool:
    if rpm_limit <= 0:
        return True
    now_ts = time.time()
    window_start = now_ts - 60.0
    if get_redis_url():
        try:
            from django_redis import get_redis_connection

            conn = get_redis_connection("default")
            redis_key = f"{VK_RPM_PREFIX}{virtual_key_id}"
            member = f"{now_ts:.6f}:{secrets.token_hex(4)}"
            pipe = conn.pipeline()
            pipe.zremrangebyscore(redis_key, 0, window_start)
            pipe.zcard(redis_key)
            _, current_count = pipe.execute()
            if int(current_count) >= rpm_limit:
                return False
            pipe = conn.pipeline()
            pipe.zadd(redis_key, {member: now_ts})
            pipe.expire(redis_key, 70)
            pipe.execute()
            return True
        except Exception:
            logger.warning("AI gateway redis RPM check failed, falling back to local memory", exc_info=True)

    with _LOCAL_RPM_LOCK:
        window = _LOCAL_RPM_WINDOWS.setdefault(virtual_key_id, deque())
        while window and window[0] < window_start:
            window.popleft()
        if len(window) >= rpm_limit:
            return False
        window.append(now_ts)
        return True


def _extract_auth_token(request) -> str:
    auth_header = str(request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        candidate = auth_header[7:].strip()
        if candidate:
            return candidate
    api_key = str(request.headers.get("x-api-key") or "").strip()
    if api_key:
        return api_key
    goog_key = str(request.headers.get("x-goog-api-key") or "").strip()
    if goog_key:
        return goog_key
    query_key = str(request.GET.get("key") or "").strip()
    if query_key:
        return query_key
    return ""


def _parse_header_project_id(request) -> int | None:
    raw = request.headers.get("X-TaskNexus-Project-Id") or request.GET.get("project_id")
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise GatewayError(400, "无效的 project_id。", "invalid_project_id")


def _authenticate_virtual_key_sync(raw_token: str, path_project_id: int | None) -> GatewayAuthContext:
    key_hash = _hash_token(raw_token)
    cache_key = _vk_cache_key(key_hash)
    record = cache.get(cache_key)
    if not isinstance(record, dict):
        instance = (
            AiVirtualKey.objects.filter(key_hash=key_hash)
            .values(
                "id",
                "project_id",
                "user_id",
                "agent_id",
                "allowed_models",
                "rpm_limit",
                "max_total_tokens",
                "used_total_tokens",
                "expires_at",
                "revoked_at",
            )
            .first()
        )
        if instance is None:
            raise GatewayError(401, "虚拟密钥无效或不存在。", "invalid_virtual_key")
        record = {
            "id": instance["id"],
            "project_id": instance["project_id"],
            "user_id": instance["user_id"],
            "agent_id": instance["agent_id"] or "",
            "allowed_models": list(instance["allowed_models"] or []),
            "rpm_limit": int(instance["rpm_limit"] or 0),
            "max_total_tokens": instance["max_total_tokens"],
            "used_total_tokens": int(instance["used_total_tokens"] or 0),
            "expires_at": instance["expires_at"].isoformat() if instance["expires_at"] else None,
            "revoked_at": instance["revoked_at"].isoformat() if instance["revoked_at"] else None,
        }
        cache.set(cache_key, record, VK_CACHE_TTL_SECONDS)

    if record.get("revoked_at"):
        raise GatewayError(401, "该虚拟密钥已被吊销。", "virtual_key_revoked")
    expires_at = _parse_iso_datetime(record.get("expires_at"))
    if expires_at is not None and expires_at <= timezone.now():
        raise GatewayError(401, "该虚拟密钥已过期。", "virtual_key_expired")
    project_id = int(record["project_id"])
    if path_project_id is not None and project_id != int(path_project_id):
        raise GatewayError(403, "虚拟密钥所属项目与请求目标项目不一致。", "project_mismatch")
    max_tokens = record.get("max_total_tokens")
    used_tokens = int(record.get("used_total_tokens") or 0)
    if max_tokens is not None and used_tokens >= int(max_tokens):
        raise GatewayError(429, "该虚拟密钥已达到 Token 预算上限。", "token_budget_exceeded")
    rpm_limit = int(record.get("rpm_limit") or 0)
    if not _check_rpm_limit_sync(int(record["id"]), rpm_limit):
        raise GatewayError(429, "请求频率超出虚拟密钥 RPM 限制，请稍后重试。", "rate_limit_exceeded")
    return GatewayAuthContext(
        auth_source=AiGatewayUsageLog.AUTH_SOURCE_VIRTUAL_KEY,
        user_id=record.get("user_id"),
        project_id=project_id,
        virtual_key_id=int(record["id"]),
        virtual_key_hash=key_hash,
        bound_agent_id=str(record.get("agent_id") or ""),
        allowed_models=list(record.get("allowed_models") or []),
        has_token_budget=max_tokens is not None,
    )


def _authenticate_pat_sync(django_request, raw_token: str, target_project_id: int | None) -> GatewayAuthContext:
    drf_request = Request(django_request)
    original_auth = drf_request.META.get("HTTP_AUTHORIZATION")
    drf_request.META["HTTP_AUTHORIZATION"] = f"Bearer {raw_token}"
    try:
        auth_result = PersonalAccessTokenAuthentication().authenticate(drf_request)
    except APIException as exc:
        raise GatewayError(401, str(exc.detail or "PAT 认证失败。"), "invalid_pat") from exc
    finally:
        if original_auth is None:
            drf_request.META.pop("HTTP_AUTHORIZATION", None)
        else:
            drf_request.META["HTTP_AUTHORIZATION"] = original_auth

    if auth_result is None:
        raise GatewayError(401, "未提供有效的平台 PAT 凭证。", "unauthenticated")
    user, _ = auth_result
    if user is None or not getattr(user, "is_authenticated", False):
        raise GatewayError(401, "未认证或 PAT 凭证无效。", "unauthenticated")
    if target_project_id is None:
        raise GatewayError(
            400,
            "使用 PAT 访问中转站时必须提供项目 ID（路径参数、X-TaskNexus-Project-Id 头或 project_id 查询参数）。",
            "missing_project_id",
        )
    try:
        project = _get_project(target_project_id)
        _check_permission(user, project, "agent.run")
    except AgentRunError as exc:
        raise GatewayError(exc.status, exc.message, exc.code) from exc

    return GatewayAuthContext(
        auth_source=AiGatewayUsageLog.AUTH_SOURCE_PAT,
        user_id=user.id,
        project_id=project.id,
        virtual_key_id=None,
        virtual_key_hash="",
        bound_agent_id="",
        allowed_models=[],
        has_token_budget=False,
    )


async def _authenticate_gateway(request, *, path_project_id: int | None = None) -> GatewayAuthContext:
    raw_token = _extract_auth_token(request)
    if not raw_token:
        raise GatewayError(401, "缺少 API Key（请提供虚拟密钥 sk-tn-* 或平台 PAT tnpat_*）。", "unauthenticated")
    if raw_token.startswith(VIRTUAL_KEY_PREFIX):
        return await sync_to_async(_authenticate_virtual_key_sync, thread_sensitive=False)(raw_token, path_project_id)
    if raw_token.startswith(PAT_TOKEN_PREFIX):
        target_project = path_project_id if path_project_id is not None else _parse_header_project_id(request)
        return await sync_to_async(_authenticate_pat_sync, thread_sensitive=False)(request, raw_token, target_project)
    raise GatewayError(401, "不支持的密钥格式，请使用 TaskNexus 虚拟密钥（sk-tn-*）或平台 PAT（tnpat_*）。", "unauthenticated")


def _validate_subpath(subpath: str) -> str:
    cleaned = str(subpath or "").strip()
    if not cleaned:
        raise GatewayError(400, "缺少上游请求路径。", "invalid_path")
    if (
        cleaned.startswith("//")
        or "://" in cleaned
        or "\\" in cleaned
        or any(ch in cleaned for ch in ("\r", "\n", "\x00"))
    ):
        raise GatewayError(400, "非法的转发路径。", "invalid_path")
    normalized = cleaned.lstrip("/")
    if not normalized:
        raise GatewayError(400, "缺少上游请求路径。", "invalid_path")
    parts = normalized.split("/")
    if any(part in ("..", ".") for part in parts):
        raise GatewayError(400, "转发路径不能包含相对段（. 或 ..）。", "invalid_path")
    return normalized


def _join_upstream_url(
    base_url: str,
    subpath: str,
    query_string: str,
    strip_query_keys: tuple[str, ...],
) -> str:
    clean_base = base_url.rstrip("/")
    clean_sub = subpath.lstrip("/")
    if clean_base.endswith("/v1") and (clean_sub == "v1" or clean_sub.startswith("v1/")):
        clean_sub = clean_sub[2:].lstrip("/")
    elif clean_base.endswith("/v1beta") and (clean_sub == "v1beta" or clean_sub.startswith("v1beta/")):
        clean_sub = clean_sub[6:].lstrip("/")
    url = f"{clean_base}/{clean_sub}" if clean_sub else clean_base
    if query_string:
        blocked = {key.lower() for key in strip_query_keys}
        kept = [
            (k, v)
            for k, v in parse_qsl(query_string, keep_blank_values=True)
            if k.lower() not in blocked
        ]
        if kept:
            url = f"{url}?{urlencode(kept, doseq=True)}"
    return url


def _resolve_agent_and_spec_sync(project_id: int, agent_id: str) -> tuple[ResolvedAgent, RelaySpec, str]:
    try:
        agent = resolve_project_agent(project_id, agent_id, include_secrets=True)
    except AgentConfigError as exc:
        raise GatewayError(404, str(exc), "agent_not_found") from exc
    if not agent.available or agent.provider is None:
        raise GatewayError(503, agent.unavailable_reason or "该 Agent 当前不可用。", "agent_unavailable")
    try:
        spec = resolve_relay_spec(agent)
    except ValueError as exc:
        raise GatewayError(400, str(exc), "relay_unsupported") from exc
    proxy_url = _resolve_vpn_proxy_sync(agent)
    return agent, spec, proxy_url


def _resolve_vpn_proxy_sync(agent: ResolvedAgent) -> str:
    runner_key = str(agent.runner or "").strip()
    if not runner_key:
        return ""
    execution = get_execution_config(include_secrets=False)
    runners = execution.get("runners") if isinstance(execution.get("runners"), dict) else {}
    runner_entry = runners.get(runner_key) if isinstance(runners.get(runner_key), dict) else None
    needs_vpn = bool(runner_entry.get("vpn")) if runner_entry is not None else (runner_key == "vpn")
    if not needs_vpn:
        return ""
    vpn_service = get_service("vpn.egress")
    if vpn_service is None:
        raise GatewayError(503, "VPN 出口服务未就绪，请在系统设置 → VPN 检查。", "vpn_unavailable")
    proxy_url = str(vpn_service.proxy_url() or "").strip()
    if not proxy_url:
        raise GatewayError(503, "VPN 出口不可用，请在系统设置 → VPN 查看。", "vpn_unavailable")
    return proxy_url


def _extract_gemini_model(rest: str) -> str:
    clean = str(rest or "").strip().lstrip("/")
    if clean.startswith("models/"):
        clean = clean[len("models/") :]
    return clean.split(":", 1)[0].strip()


def _rewrite_gemini_rest(rest: str, real_model: str) -> str:
    clean = str(rest or "").strip().lstrip("/")
    prefix = "models/" if clean.startswith("models/") else ""
    body = clean[len(prefix) :]
    if ":" in body:
        _, action = body.split(":", 1)
        return f"{prefix}{real_model}:{action}"
    return f"{prefix}{real_model}"


def _enforce_model_policy(
    auth: GatewayAuthContext,
    agent: ResolvedAgent,
    requested_model: str,
    effective_model: str,
) -> None:
    if auth.allowed_models:
        candidates = {item for item in (requested_model, effective_model) if item}
        if not candidates or not any(item in auth.allowed_models for item in candidates):
            raise GatewayError(
                403,
                f"模型 {requested_model or effective_model} 不在该虚拟密钥允许的模型白名单内。",
                "model_not_allowed",
            )
    if effective_model and agent.available_models and effective_model not in agent.available_models:
        raise GatewayError(
            400,
            f"模型 {effective_model} 不在 Agent {agent.name} 允许的模型列表内。",
            "model_not_allowed",
        )


def _resolve_unified_target_sync(
    auth: GatewayAuthContext,
    *,
    expected_protocol: str,
    requested_model: str,
) -> tuple[ResolvedAgent, RelaySpec, str, str]:
    project_agents = list_project_agents(auth.project_id, include_unavailable=False)
    agent_map = {item.id: item for item in project_agents}

    selected_agent_id = ""
    effective_model = str(requested_model or "").strip()
    if "/" in effective_model:
        prefix, remainder = effective_model.split("/", 1)
        if prefix in agent_map and remainder.strip():
            selected_agent_id = prefix
            effective_model = remainder.strip()

    if auth.bound_agent_id:
        if selected_agent_id and selected_agent_id != auth.bound_agent_id:
            raise GatewayError(403, f"该虚拟密钥已绑定 Agent {auth.bound_agent_id}，不允许访问 {selected_agent_id}。", "agent_forbidden")
        selected_agent_id = auth.bound_agent_id

    if not selected_agent_id:
        protocol_candidates = [
            item
            for item in project_agents
            if item.relay_supported and item.relay_protocol == expected_protocol
        ]
        if not protocol_candidates:
            raise GatewayError(
                400,
                f"当前项目未配置支持 {expected_protocol} 协议的中转 Agent。",
                "no_matching_agent",
            )
        default_id = get_project_default_agent_id(auth.project_id)
        if effective_model:
            model_matches = [
                item
                for item in protocol_candidates
                if effective_model in item.available_models or effective_model == item.default_model
            ]
            if len(model_matches) == 1:
                selected_agent_id = model_matches[0].id
            elif len(model_matches) > 1:
                preferred = next((item.id for item in model_matches if item.id == default_id), model_matches[0].id)
                selected_agent_id = preferred
        if not selected_agent_id:
            if len(protocol_candidates) == 1:
                selected_agent_id = protocol_candidates[0].id
            else:
                preferred = next((item.id for item in protocol_candidates if item.id == default_id), "")
                if preferred:
                    selected_agent_id = preferred
                else:
                    names = "、".join(item.id for item in protocol_candidates)
                    raise GatewayError(
                        400,
                        f"存在多个支持 {expected_protocol} 协议的 Agent（{names}），请使用 <agent_id>/<model> 指定目标 Agent 或绑定专属虚拟密钥。",
                        "ambiguous_agent",
                    )

    agent, spec, proxy_url = _resolve_agent_and_spec_sync(auth.project_id, selected_agent_id)
    if spec.protocol != expected_protocol:
        raise GatewayError(
            400,
            f"Agent {agent.name}（协议 {spec.protocol}）与当前接口协议（{expected_protocol}）不匹配。",
            "protocol_mismatch",
        )
    _enforce_model_policy(auth, agent, requested_model, effective_model)
    return agent, spec, proxy_url, effective_model


def _list_gateway_models_sync(auth: GatewayAuthContext) -> list[dict[str, Any]]:
    project_agents = list_project_agents(auth.project_id, include_unavailable=False)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for agent in project_agents:
        if not agent.relay_supported:
            continue
        if auth.bound_agent_id and agent.id != auth.bound_agent_id:
            continue
        raw_models = list(agent.available_models)
        if not raw_models and agent.default_model:
            raw_models = [agent.default_model]
        if not raw_models:
            raw_models = [agent.id]
        for model_name in raw_models:
            prefixed = f"{agent.id}/{model_name}"
            if auth.allowed_models and model_name not in auth.allowed_models and prefixed not in auth.allowed_models:
                continue
            item_id = model_name if model_name not in seen else prefixed
            if item_id in seen:
                continue
            seen.add(item_id)
            items.append(
                {
                    "id": item_id,
                    "object": "model",
                    "owned_by": agent.id,
                    "tasknexus_agent_id": agent.id,
                    "tasknexus_agent_name": agent.name,
                    "provider": agent.provider_key,
                    "protocol": agent.relay_protocol,
                }
            )
    return items


def _int_value(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    return 0


class _UsageExtractor:
    def __init__(self, protocol: str, is_stream: bool, initial_model: str = ""):
        self.protocol = protocol
        self.is_stream = is_stream
        self.model = initial_model
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_tokens = 0
        self.total_tokens = 0
        self._sse_buffer = ""
        self._body_buffer = bytearray()
        self._error_buffer = bytearray()

    def feed(self, chunk: bytes, *, capture_error: bool = False) -> None:
        if not chunk:
            return
        if capture_error and len(self._error_buffer) < 4096:
            self._error_buffer.extend(chunk[: 4096 - len(self._error_buffer)])
        if self.is_stream:
            text = chunk.decode("utf-8", errors="replace")
            self._sse_buffer += text
            if len(self._sse_buffer) > MAX_SSE_LINE_CHARS:
                self._sse_buffer = self._sse_buffer[-MAX_SSE_LINE_CHARS:]
            while "\n" in self._sse_buffer:
                line, self._sse_buffer = self._sse_buffer.split("\n", 1)
                self._consume_sse_line(line)
        elif len(self._body_buffer) < MAX_NON_STREAM_CAPTURE_BYTES:
            remaining = MAX_NON_STREAM_CAPTURE_BYTES - len(self._body_buffer)
            self._body_buffer.extend(chunk[:remaining])

    def finalize(self) -> None:
        if self.is_stream:
            if self._sse_buffer.strip():
                self._consume_sse_line(self._sse_buffer)
                self._sse_buffer = ""
        elif self._body_buffer:
            try:
                payload = json.loads(bytes(self._body_buffer).decode("utf-8", errors="replace"))
            except ValueError:
                return
            if isinstance(payload, dict):
                self._extract_from_payload(payload)
            elif isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict):
                        self._extract_from_payload(item)

    def error_snippet(self) -> str:
        if not self._error_buffer:
            return ""
        return bytes(self._error_buffer).decode("utf-8", errors="replace").strip()[:MAX_ERROR_SNIPPET_CHARS]

    def summary(self) -> tuple[str, int, int, int, int]:
        total = self.total_tokens or (self.input_tokens + self.output_tokens)
        return self.model, self.input_tokens, self.output_tokens, self.cache_read_tokens, total

    def _consume_sse_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line.startswith("data:"):
            return
        data_text = line[5:].strip()
        if not data_text or data_text == "[DONE]":
            return
        try:
            payload = json.loads(data_text)
        except ValueError:
            return
        if isinstance(payload, dict):
            self._extract_from_payload(payload)

    def _extract_from_payload(self, payload: dict[str, Any]) -> None:
        if isinstance(payload.get("model"), str) and payload["model"].strip():
            self.model = payload["model"].strip()
        if isinstance(payload.get("modelVersion"), str) and payload["modelVersion"].strip():
            self.model = payload["modelVersion"].strip()

        event_type = str(payload.get("type") or "")
        if event_type == "message_start" and isinstance(payload.get("message"), dict):
            message = payload["message"]
            if isinstance(message.get("model"), str) and message["model"].strip():
                self.model = message["model"].strip()
            self._apply_anthropic_usage(message.get("usage"))
            return
        if event_type == "message_delta":
            self._apply_anthropic_usage(payload.get("usage"))
            return
        if event_type in ("response.completed", "response.done") and isinstance(payload.get("response"), dict):
            response_obj = payload["response"]
            if isinstance(response_obj.get("model"), str) and response_obj["model"].strip():
                self.model = response_obj["model"].strip()
            self._apply_openai_usage(response_obj.get("usage"))
            return

        if isinstance(payload.get("usageMetadata"), dict):
            self._apply_gemini_usage(payload["usageMetadata"])
            return
        if isinstance(payload.get("usage"), dict):
            if self.protocol == "anthropic":
                self._apply_anthropic_usage(payload["usage"])
            else:
                self._apply_openai_usage(payload["usage"])

    def _apply_anthropic_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        raw_input = _int_value(usage.get("input_tokens"))
        cache_creation = _int_value(usage.get("cache_creation_input_tokens"))
        cache_read = _int_value(usage.get("cache_read_input_tokens"))
        if raw_input or cache_creation or cache_read:
            self.input_tokens = max(self.input_tokens, raw_input + cache_creation + cache_read)
        if cache_read:
            self.cache_read_tokens = max(self.cache_read_tokens, cache_read)
        output_tokens = _int_value(usage.get("output_tokens"))
        if output_tokens:
            self.output_tokens = max(self.output_tokens, output_tokens)
        self.total_tokens = self.input_tokens + self.output_tokens

    def _apply_openai_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        input_tokens = _int_value(usage.get("prompt_tokens")) or _int_value(usage.get("input_tokens"))
        output_tokens = _int_value(usage.get("completion_tokens")) or _int_value(usage.get("output_tokens"))
        total_tokens = _int_value(usage.get("total_tokens"))
        details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details")
        cached = _int_value(details.get("cached_tokens")) if isinstance(details, dict) else 0
        if input_tokens:
            self.input_tokens = max(self.input_tokens, input_tokens)
        if output_tokens:
            self.output_tokens = max(self.output_tokens, output_tokens)
        if cached:
            self.cache_read_tokens = max(self.cache_read_tokens, cached)
        if total_tokens:
            self.total_tokens = max(self.total_tokens, total_tokens)

    def _apply_gemini_usage(self, usage: dict[str, Any]) -> None:
        prompt_tokens = _int_value(usage.get("promptTokenCount"))
        candidates_tokens = _int_value(usage.get("candidatesTokenCount"))
        thoughts_tokens = _int_value(usage.get("thoughtsTokenCount"))
        cached_tokens = _int_value(usage.get("cachedContentTokenCount"))
        total_tokens = _int_value(usage.get("totalTokenCount"))
        if prompt_tokens:
            self.input_tokens = max(self.input_tokens, prompt_tokens)
        out_sum = candidates_tokens + thoughts_tokens
        if out_sum:
            self.output_tokens = max(self.output_tokens, out_sum)
        if cached_tokens:
            self.cache_read_tokens = max(self.cache_read_tokens, cached_tokens)
        if total_tokens:
            self.total_tokens = max(self.total_tokens, total_tokens)


def _record_usage_sync(
    *,
    auth: GatewayAuthContext,
    agent_id: str,
    provider: str,
    model: str,
    endpoint_path: str,
    status_code: int,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    total_tokens: int,
    latency_ms: int,
    is_stream: bool,
    error_message: str,
) -> None:
    AiGatewayUsageLog.objects.create(
        virtual_key_id=auth.virtual_key_id,
        auth_source=auth.auth_source,
        project_id=auth.project_id,
        user_id=auth.user_id,
        agent_id=agent_id,
        provider=provider,
        model=model[:255],
        endpoint_path=endpoint_path[:255],
        status_code=status_code,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        is_stream=is_stream,
        error_message=error_message[:MAX_ERROR_SNIPPET_CHARS],
    )
    if auth.virtual_key_id is not None:
        now_dt = timezone.now()
        updates: dict[str, Any] = {"last_used_at": now_dt}
        if total_tokens > 0:
            updates["used_total_tokens"] = F("used_total_tokens") + total_tokens
        AiVirtualKey.objects.filter(id=auth.virtual_key_id).update(**updates)
        if auth.has_token_budget and total_tokens > 0 and auth.virtual_key_hash:
            cache.delete(_vk_cache_key(auth.virtual_key_hash))


def _build_outbound_headers(request, spec: RelaySpec) -> dict[str, str]:
    stripped = set(HOP_BY_HOP_HEADERS)
    stripped.update(header.lower() for header in spec.strip_auth_headers)
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        if key.lower() in stripped:
            continue
        headers[key] = value
    headers["Accept-Encoding"] = "identity"
    for key, value in spec.upstream_headers.items():
        headers[key] = value
    return headers


async def _forward_request(
    request,
    *,
    auth: GatewayAuthContext,
    agent: ResolvedAgent,
    spec: RelaySpec,
    proxy_url: str,
    upstream_subpath: str,
    body_bytes: bytes,
    initial_model: str,
    endpoint_path: str,
    expect_stream: bool,
):
    query_string = request.META.get("QUERY_STRING", "")
    upstream_url = _join_upstream_url(
        spec.upstream_base_url,
        upstream_subpath,
        query_string,
        spec.strip_query_keys,
    )
    headers = _build_outbound_headers(request, spec)
    client = _get_httpx_client(proxy_url)
    started = time.monotonic()

    try:
        upstream_req = client.build_request(
            method=request.method,
            url=upstream_url,
            headers=headers,
            content=body_bytes if body_bytes else None,
        )
        upstream_resp = await client.send(upstream_req, stream=True)
    except httpx.TimeoutException as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        await sync_to_async(_record_usage_sync, thread_sensitive=False)(
            auth=auth,
            agent_id=agent.id,
            provider=agent.provider_key,
            model=initial_model,
            endpoint_path=endpoint_path,
            status_code=504,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            total_tokens=0,
            latency_ms=latency_ms,
            is_stream=expect_stream,
            error_message=f"上游连接超时：{exc}",
        )
        return GatewayError(504, f"上游模型服务响应超时：{exc}", "upstream_timeout").to_response()
    except httpx.HTTPError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        await sync_to_async(_record_usage_sync, thread_sensitive=False)(
            auth=auth,
            agent_id=agent.id,
            provider=agent.provider_key,
            model=initial_model,
            endpoint_path=endpoint_path,
            status_code=502,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            total_tokens=0,
            latency_ms=latency_ms,
            is_stream=expect_stream,
            error_message=f"上游请求失败：{exc}",
        )
        return GatewayError(502, f"上游模型服务不可达：{exc}", "upstream_error").to_response()

    content_type = upstream_resp.headers.get("content-type") or "application/octet-stream"
    is_stream = expect_stream or "text/event-stream" in content_type.lower()
    extractor = _UsageExtractor(spec.protocol, is_stream, initial_model=initial_model)
    status_code = upstream_resp.status_code

    async def stream_body() -> AsyncIterator[bytes]:
        stream_error = ""
        try:
            async for chunk in upstream_resp.aiter_bytes():
                if not chunk:
                    continue
                extractor.feed(chunk, capture_error=status_code >= 400)
                yield chunk
        except Exception as exc:
            stream_error = str(exc)
            raise
        finally:
            await upstream_resp.aclose()
            extractor.finalize()
            model_name, in_tok, out_tok, cache_tok, total_tok = extractor.summary()
            latency_ms = int((time.monotonic() - started) * 1000)
            error_text = stream_error or (extractor.error_snippet() if status_code >= 400 else "")
            try:
                await sync_to_async(_record_usage_sync, thread_sensitive=False)(
                    auth=auth,
                    agent_id=agent.id,
                    provider=agent.provider_key,
                    model=model_name,
                    endpoint_path=endpoint_path,
                    status_code=status_code,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cache_read_tokens=cache_tok,
                    total_tokens=total_tok,
                    latency_ms=latency_ms,
                    is_stream=is_stream,
                    error_message=error_text,
                )
            except Exception:
                logger.exception("AI gateway failed to persist usage log")

    response = StreamingHttpResponse(
        stream_body(),
        status=status_code,
        content_type=content_type,
    )
    for key, value in upstream_resp.headers.items():
        if key.lower() in STRIPPED_RESPONSE_HEADERS:
            continue
        response[key] = value
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


def _parse_json_body(raw_body: bytes) -> dict[str, Any] | None:
    if not raw_body:
        return None
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def gateway_models_view(request):
    if request.method != "GET":
        return GatewayError(405, "仅支持 GET 请求。", "method_not_allowed").to_response()
    try:
        auth = await _authenticate_gateway(request)
        models = await sync_to_async(_list_gateway_models_sync, thread_sensitive=False)(auth)
    except GatewayError as exc:
        return exc.to_response()
    return JsonResponse({"object": "list", "data": models})


async def _handle_unified_json_endpoint(
    request,
    *,
    expected_protocol: str,
    upstream_subpath: str,
    endpoint_label: str,
):
    if request.method != "POST":
        return GatewayError(405, "仅支持 POST 请求。", "method_not_allowed").to_response()
    try:
        auth = await _authenticate_gateway(request)
        raw_body = request.body or b""
        payload = _parse_json_body(raw_body)
        if payload is None:
            raise GatewayError(400, "请求体必须是合法 JSON 对象。", "invalid_request")
        requested_model = str(payload.get("model") or "").strip()
        agent, spec, proxy_url, effective_model = await sync_to_async(
            _resolve_unified_target_sync,
            thread_sensitive=False,
        )(
            auth,
            expected_protocol=expected_protocol,
            requested_model=requested_model,
        )
        if effective_model and effective_model != requested_model:
            payload["model"] = effective_model
            forward_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        else:
            forward_body = raw_body
        expect_stream = bool(payload.get("stream"))
    except GatewayError as exc:
        return exc.to_response()

    return await _forward_request(
        request,
        auth=auth,
        agent=agent,
        spec=spec,
        proxy_url=proxy_url,
        upstream_subpath=upstream_subpath,
        body_bytes=forward_body,
        initial_model=effective_model or requested_model,
        endpoint_path=endpoint_label,
        expect_stream=expect_stream,
    )


async def gateway_anthropic_messages_view(request):
    return await _handle_unified_json_endpoint(
        request,
        expected_protocol="anthropic",
        upstream_subpath="v1/messages",
        endpoint_label="/gateway/v1/messages",
    )


async def gateway_anthropic_count_tokens_view(request):
    return await _handle_unified_json_endpoint(
        request,
        expected_protocol="anthropic",
        upstream_subpath="v1/messages/count_tokens",
        endpoint_label="/gateway/v1/messages/count_tokens",
    )


async def gateway_openai_chat_view(request):
    return await _handle_unified_json_endpoint(
        request,
        expected_protocol="openai",
        upstream_subpath="v1/chat/completions",
        endpoint_label="/gateway/v1/chat/completions",
    )


async def gateway_openai_responses_view(request):
    return await _handle_unified_json_endpoint(
        request,
        expected_protocol="openai",
        upstream_subpath="v1/responses",
        endpoint_label="/gateway/v1/responses",
    )


async def gateway_gemini_models_view(request, rest: str):
    if request.method not in ("GET", "POST"):
        return GatewayError(405, "仅支持 GET 或 POST 请求。", "method_not_allowed").to_response()
    try:
        auth = await _authenticate_gateway(request)
        clean_rest = _validate_subpath(rest)
        requested_model = _extract_gemini_model(clean_rest)
        agent, spec, proxy_url, effective_model = await sync_to_async(
            _resolve_unified_target_sync,
            thread_sensitive=False,
        )(
            auth,
            expected_protocol="gemini",
            requested_model=requested_model,
        )
        rewritten_rest = (
            _rewrite_gemini_rest(clean_rest, effective_model)
            if effective_model and effective_model != requested_model
            else clean_rest
        )
        upstream_subpath = f"v1beta/models/{rewritten_rest}"
        expect_stream = ":streamGenerateContent" in clean_rest or str(request.GET.get("alt") or "").lower() == "sse"
    except GatewayError as exc:
        return exc.to_response()

    return await _forward_request(
        request,
        auth=auth,
        agent=agent,
        spec=spec,
        proxy_url=proxy_url,
        upstream_subpath=upstream_subpath,
        body_bytes=request.body or b"",
        initial_model=effective_model or requested_model,
        endpoint_path=f"/gateway/v1beta/models/{rewritten_rest}",
        expect_stream=expect_stream,
    )


async def _handle_passthrough_relay(request, *, path_project_id: int | None, agent_id: str, subpath: str):
    if request.method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return GatewayError(405, f"不支持的请求方法：{request.method}。", "method_not_allowed").to_response()
    try:
        auth = await _authenticate_gateway(request, path_project_id=path_project_id)
        if auth.bound_agent_id and auth.bound_agent_id != agent_id:
            raise GatewayError(
                403,
                f"该虚拟密钥已限定 Agent {auth.bound_agent_id}，无权访问 {agent_id}。",
                "agent_forbidden",
            )
        clean_subpath = _validate_subpath(subpath)
        agent, spec, proxy_url = await sync_to_async(_resolve_agent_and_spec_sync, thread_sensitive=False)(
            auth.project_id,
            agent_id,
        )
        raw_body = request.body or b""
        payload = _parse_json_body(raw_body) if request.method in ("POST", "PUT", "PATCH") else None
        requested_model = ""
        if payload is not None and payload.get("model"):
            requested_model = str(payload.get("model") or "").strip()
        elif spec.protocol == "gemini" and "models/" in clean_subpath:
            after_models = clean_subpath.split("models/", 1)[1]
            requested_model = _extract_gemini_model(after_models)
        if requested_model:
            _enforce_model_policy(auth, agent, requested_model, requested_model)
        expect_stream = (
            bool(payload and payload.get("stream"))
            or ":streamGenerateContent" in clean_subpath
            or str(request.GET.get("alt") or "").lower() == "sse"
        )
    except GatewayError as exc:
        return exc.to_response()

    return await _forward_request(
        request,
        auth=auth,
        agent=agent,
        spec=spec,
        proxy_url=proxy_url,
        upstream_subpath=clean_subpath,
        body_bytes=raw_body,
        initial_model=requested_model,
        endpoint_path=f"/relay/{agent_id}/{clean_subpath}",
        expect_stream=expect_stream,
    )


async def relay_project_agent_view(request, project_id: int, agent_id: str, subpath: str):
    return await _handle_passthrough_relay(
        request,
        path_project_id=project_id,
        agent_id=agent_id,
        subpath=subpath,
    )


async def relay_agent_view(request, agent_id: str, subpath: str):
    return await _handle_passthrough_relay(
        request,
        path_project_id=None,
        agent_id=agent_id,
        subpath=subpath,
    )


class VirtualKeyService:
    def issue_virtual_key(
        self,
        *,
        user,
        project_id: Any,
        name: str,
        key_type: str = AiVirtualKey.KEY_TYPE_USER,
        agent_id: str = "",
        allowed_models: list[str] | None = None,
        rpm_limit: int = 60,
        max_total_tokens: int | None = None,
        expires_days: int | None = None,
        ttl_seconds: int | None = None,
        metadata: dict[str, Any] | None = None,
        skip_permission_check: bool = False,
    ) -> tuple[str, AiVirtualKey]:
        project = _get_project(project_id)
        if not skip_permission_check:
            _check_permission(user, project, "agent.run")
        clean_name = str(name or "").strip()
        if not clean_name:
            raise AgentRunError("虚拟密钥名称不能为空。")
        if len(clean_name) > 128:
            raise AgentRunError("虚拟密钥名称长度不能超过 128 个字符。")
        if key_type not in (AiVirtualKey.KEY_TYPE_USER, AiVirtualKey.KEY_TYPE_EPHEMERAL):
            raise AgentRunError("不支持的虚拟密钥类型。")

        clean_agent_id = str(agent_id or "").strip()
        if clean_agent_id:
            try:
                agent = resolve_project_agent(project.id, clean_agent_id, include_secrets=True)
                resolve_relay_spec(agent)
            except (AgentConfigError, ValueError) as exc:
                raise AgentRunError(str(exc)) from exc

        cleaned_models: list[str] = []
        if allowed_models not in (None, ""):
            if not isinstance(allowed_models, list):
                raise AgentRunError("allowed_models 必须是字符串列表。")
            for item in allowed_models:
                try:
                    model_name = validate_model_name(item, "allowed_models")
                except AgentConfigError as exc:
                    raise AgentRunError(str(exc)) from exc
                if model_name and model_name not in cleaned_models:
                    cleaned_models.append(model_name)

        try:
            parsed_rpm = int(rpm_limit if rpm_limit not in (None, "") else 60)
        except (TypeError, ValueError):
            raise AgentRunError("rpm_limit 必须是整数。")
        if parsed_rpm < 0 or parsed_rpm > 10000:
            raise AgentRunError("rpm_limit 必须在 0 到 10000 之间。")

        parsed_budget: int | None = None
        if max_total_tokens not in (None, ""):
            try:
                parsed_budget = int(max_total_tokens)
            except (TypeError, ValueError):
                raise AgentRunError("max_total_tokens 必须是整数。")
            if parsed_budget <= 0:
                raise AgentRunError("max_total_tokens 必须大于 0。")

        expires_at: datetime | None = None
        if ttl_seconds not in (None, ""):
            try:
                parsed_ttl = int(ttl_seconds)
            except (TypeError, ValueError):
                raise AgentRunError("ttl_seconds 必须是正整数。")
            if parsed_ttl <= 0:
                raise AgentRunError("ttl_seconds 必须是正整数。")
            expires_at = timezone.now() + timedelta(seconds=parsed_ttl)
        elif expires_days not in (None, ""):
            try:
                parsed_days = int(expires_days)
            except (TypeError, ValueError):
                raise AgentRunError("expires_days 必须是正整数。")
            if parsed_days <= 0 or parsed_days > 3650:
                raise AgentRunError("expires_days 必须在 1 到 3650 天之间。")
            expires_at = timezone.now() + timedelta(days=parsed_days)

        raw_key = f"{VIRTUAL_KEY_PREFIX}{secrets.token_urlsafe(32)}"
        key_hash = _hash_token(raw_key)
        instance = AiVirtualKey.objects.create(
            name=clean_name,
            key_prefix=raw_key[:14],
            key_hash=key_hash,
            key_type=key_type,
            project_id=project.id,
            user=user,
            agent_id=clean_agent_id,
            allowed_models=cleaned_models,
            rpm_limit=parsed_rpm,
            max_total_tokens=parsed_budget,
            expires_at=expires_at,
            metadata=dict(metadata or {}),
        )
        return raw_key, instance

    def revoke_virtual_key(
        self,
        user,
        key_id: int,
        *,
        project_id: int | None = None,
        skip_permission_check: bool = False,
    ) -> AiVirtualKey:
        instance = AiVirtualKey.objects.select_related("user").filter(id=int(key_id)).first()
        if instance is None:
            raise AgentRunError("虚拟密钥不存在。", code="not_found", status=404)
        if project_id is not None and instance.project_id != int(project_id):
            raise AgentRunError("虚拟密钥不属于当前项目。", code="not_found", status=404)
        if not skip_permission_check:
            project = _get_project(instance.project_id)
            _check_permission(user, project, "agent.run")
        if instance.revoked_at is None:
            instance.revoked_at = timezone.now()
            instance.save(update_fields=["revoked_at", "updated_at"])
        cache.delete(_vk_cache_key(instance.key_hash))
        return instance

    def list_project_keys(
        self,
        user,
        project_id: Any,
        *,
        include_ephemeral: bool = False,
    ) -> dict[str, Any]:
        project = _get_project(project_id)
        _check_permission(user, project, "agent.run")
        queryset = AiVirtualKey.objects.select_related("user").filter(project_id=project.id)
        if not include_ephemeral:
            queryset = queryset.filter(key_type=AiVirtualKey.KEY_TYPE_USER)
        site_url = get_site_url()
        gateway_base_url = f"{site_url}/api/stream/ai/gateway" if site_url else "/api/stream/ai/gateway"
        relay_prefix = f"{site_url}/api/stream/ai/relay/projects/{project.id}" if site_url else f"/api/stream/ai/relay/projects/{project.id}"
        agents_payload: list[dict[str, Any]] = []
        for agent in list_project_agents(project.id, include_unavailable=False):
            public = agent.to_public_dict()
            relay_url = ""
            if agent.relay_supported:
                spec_def = PROVIDER_RELAY_SPECS.get(agent.provider_key)
                suffix = str(spec_def["relay_path_suffix"]) if spec_def else ""
                relay_url = f"{relay_prefix}/{agent.id}{suffix}"
            public["relay_url"] = relay_url
            agents_payload.append(public)
        return {
            "project_id": project.id,
            "site_url": site_url,
            "gateway_base_url": gateway_base_url,
            "keys": [serialize_virtual_key(item) for item in queryset.order_by("-created_at", "-id")[:200]],
            "agents": agents_payload,
        }

    def get_project_usage(
        self,
        user,
        project_id: Any,
        *,
        days: int = 7,
        agent_id: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        project = _get_project(project_id)
        _check_permission(user, project, "agent.run")
        clamped_days = max(1, min(int(days or 7), 90))
        clamped_limit = max(1, min(int(limit or 50), 200))
        since = timezone.now() - timedelta(days=clamped_days)
        queryset = AiGatewayUsageLog.objects.select_related("user", "virtual_key").filter(
            project_id=project.id,
            created_at__gte=since,
        )
        clean_agent_id = str(agent_id or "").strip()
        if clean_agent_id:
            queryset = queryset.filter(agent_id=clean_agent_id)

        totals = queryset.aggregate(
            total_requests=Count("id"),
            success_requests=Count("id", filter=Q(status_code__lt=400)),
            error_requests=Count("id", filter=Q(status_code__gte=400)),
            input_tokens=Sum("input_tokens"),
            output_tokens=Sum("output_tokens"),
            cache_read_tokens=Sum("cache_read_tokens"),
            total_tokens=Sum("total_tokens"),
            avg_latency_ms=Avg("latency_ms"),
        )
        by_model_rows = (
            queryset.values("agent_id", "provider", "model")
            .annotate(
                requests=Count("id"),
                input_tokens=Sum("input_tokens"),
                output_tokens=Sum("output_tokens"),
                cache_read_tokens=Sum("cache_read_tokens"),
                total_tokens=Sum("total_tokens"),
                avg_latency_ms=Avg("latency_ms"),
            )
            .order_by("-total_tokens", "-requests")[:50]
        )
        recent = [
            {
                "id": row.id,
                "virtual_key_name": row.virtual_key.name if row.virtual_key else "",
                "virtual_key_prefix": row.virtual_key.key_prefix if row.virtual_key else "",
                "auth_source": row.auth_source,
                "user": _user_summary(row.user),
                "agent_id": row.agent_id,
                "provider": row.provider,
                "model": row.model,
                "endpoint_path": row.endpoint_path,
                "status_code": row.status_code,
                "input_tokens": row.input_tokens,
                "output_tokens": row.output_tokens,
                "cache_read_tokens": row.cache_read_tokens,
                "total_tokens": row.total_tokens,
                "latency_ms": row.latency_ms,
                "is_stream": row.is_stream,
                "error_message": row.error_message,
                "created_at": row.created_at.isoformat(),
            }
            for row in queryset.order_by("-created_at", "-id")[:clamped_limit]
        ]
        return {
            "project_id": project.id,
            "days": clamped_days,
            "summary": {
                "total_requests": int(totals["total_requests"] or 0),
                "success_requests": int(totals["success_requests"] or 0),
                "error_requests": int(totals["error_requests"] or 0),
                "input_tokens": int(totals["input_tokens"] or 0),
                "output_tokens": int(totals["output_tokens"] or 0),
                "cache_read_tokens": int(totals["cache_read_tokens"] or 0),
                "total_tokens": int(totals["total_tokens"] or 0),
                "avg_latency_ms": int(round(float(totals["avg_latency_ms"] or 0))),
            },
            "by_model": [
                {
                    "agent_id": row["agent_id"],
                    "provider": row["provider"],
                    "model": row["model"],
                    "requests": int(row["requests"] or 0),
                    "input_tokens": int(row["input_tokens"] or 0),
                    "output_tokens": int(row["output_tokens"] or 0),
                    "cache_read_tokens": int(row["cache_read_tokens"] or 0),
                    "total_tokens": int(row["total_tokens"] or 0),
                    "avg_latency_ms": int(round(float(row["avg_latency_ms"] or 0))),
                }
                for row in by_model_rows
            ],
            "recent_logs": recent,
        }


def cleanup_relay_lease(payload: dict[str, Any]) -> None:
    key_id = payload.get("virtual_key_id")
    if not key_id:
        return
    instance = AiVirtualKey.objects.filter(
        id=int(key_id),
        key_type=AiVirtualKey.KEY_TYPE_EPHEMERAL,
    ).first()
    if instance is None:
        return
    if instance.revoked_at is None:
        instance.revoked_at = timezone.now()
        instance.save(update_fields=["revoked_at", "updated_at"])
    cache.delete(_vk_cache_key(instance.key_hash))


virtual_key_service = VirtualKeyService()

for _gateway_view in (
    gateway_models_view,
    gateway_anthropic_messages_view,
    gateway_anthropic_count_tokens_view,
    gateway_openai_chat_view,
    gateway_openai_responses_view,
    gateway_gemini_models_view,
    relay_project_agent_view,
    relay_agent_view,
):
    _gateway_view.csrf_exempt = True
