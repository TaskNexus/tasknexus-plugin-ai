"""长连接接口：SSE 事件流与同步 invoke。

挂在 /api/stream/ 下，由 nginx / vite 转发到 daphne（ASGI），不占 gunicorn 线程。
视图是 async 的，鉴权与数据库访问通过 sync_to_async 完成。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator

from asgiref.sync import sync_to_async
from django.http import JsonResponse, StreamingHttpResponse
from rest_framework.exceptions import APIException
from rest_framework.request import Request
from rest_framework.settings import api_settings
from users.authentication import PersonalAccessTokenAuthentication

from .events import fetch_events_after, get_redis_url, run_channel
from .models import AgentRun, ChatMessage
from .serializers import serialize_message, serialize_run, serialize_session
from .services import AgentRunError, runtime_service
from .views import parse_start_run_payload

logger = logging.getLogger("django")

KEEPALIVE_SECONDS = 15
POLL_SECONDS = 2.0
MAX_STREAM_SECONDS = 3600
MAX_WAIT_SECONDS = 100
DEFAULT_WAIT_SECONDS = 60


def _authenticate(django_request, authenticator_classes) -> Any:
    request = Request(django_request)
    for authenticator_class in authenticator_classes:
        try:
            result = authenticator_class().authenticate(request)
        except APIException:
            return None
        if result is not None:
            user, _ = result
            if user is not None and getattr(user, "is_authenticated", False):
                return user
            return None
    return None


def _unauthorized() -> JsonResponse:
    return JsonResponse({"error": "未认证或凭证无效。", "code": "unauthenticated"}, status=401)


def _error(exc: AgentRunError) -> JsonResponse:
    return JsonResponse(exc.to_dict(), status=exc.status)


def _format_sse(event: dict[str, Any]) -> str:
    data = json.dumps(event, ensure_ascii=False)
    return f"id: {event['seq']}\nevent: {event['type']}\ndata: {data}\n\n"


def _format_done(run: dict[str, Any]) -> str:
    return f"event: done\ndata: {json.dumps({'run': run}, ensure_ascii=False)}\n\n"


def _load_run_state(run_id: int) -> dict[str, Any] | None:
    run = AgentRun.objects.filter(id=run_id).first()
    return serialize_run(run) if run else None


def _parse_after(request) -> int:
    raw = request.headers.get("Last-Event-ID") or request.GET.get("after") or 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


class _Waker:
    """Redis 订阅唤醒；Redis 不可用时退化为固定间隔轮询。"""

    def __init__(self, run_id: int):
        self.run_id = run_id
        self.client = None
        self.pubsub = None

    async def open(self) -> None:
        url = get_redis_url()
        if not url:
            return
        try:
            import redis.asyncio as aioredis

            self.client = aioredis.from_url(url)
            self.pubsub = self.client.pubsub()
            await self.pubsub.subscribe(run_channel(self.run_id))
        except Exception:
            logger.debug("AI SSE redis subscribe failed, falling back to polling", exc_info=True)
            await self.close()

    async def wait(self, timeout: float) -> None:
        if self.pubsub is None:
            await asyncio.sleep(timeout)
            return
        try:
            await self.pubsub.get_message(ignore_subscribe_messages=True, timeout=timeout)
        except Exception:
            logger.debug("AI SSE redis wait failed", exc_info=True)
            await self.close()
            await asyncio.sleep(timeout)

    async def close(self) -> None:
        pubsub, client = self.pubsub, self.client
        self.pubsub = self.client = None
        try:
            if pubsub is not None:
                await pubsub.aclose() if hasattr(pubsub, "aclose") else await pubsub.close()
            if client is not None:
                await client.aclose() if hasattr(client, "aclose") else await client.close()
        except Exception:
            pass


async def stream_run_events(run_id: int, after: int, *, poll_seconds: float = POLL_SECONDS) -> AsyncIterator[str]:
    waker = _Waker(run_id)
    await waker.open()
    last = after
    started = last_sent = time.monotonic()
    try:
        yield ": connected\n\n"
        while True:
            events = await sync_to_async(fetch_events_after)(run_id, last)
            for event in events:
                last = event["seq"]
                yield _format_sse(event)
            if events:
                last_sent = time.monotonic()
                continue
            run = await sync_to_async(_load_run_state)(run_id)
            if run is None:
                return
            if run["status"] in AgentRun.TERMINAL_STATUSES and run["last_seq"] <= last:
                yield _format_done(run)
                return
            if time.monotonic() - started > MAX_STREAM_SECONDS:
                # 客户端按 Last-Event-ID 重连即可续传
                return
            await waker.wait(poll_seconds)
            if time.monotonic() - last_sent >= KEEPALIVE_SECONDS:
                last_sent = time.monotonic()
                yield ": keepalive\n\n"
    finally:
        await waker.close()


async def _events_view(request, pk: int, authenticators):
    if request.method != "GET":
        return JsonResponse({"error": "只支持 GET。", "code": "invalid"}, status=405)
    user = await sync_to_async(_authenticate)(request, authenticators)
    if user is None:
        return _unauthorized()
    try:
        run = await sync_to_async(runtime_service.get_run)(user=user, run_id=pk)
    except AgentRunError as exc:
        return _error(exc)
    response = StreamingHttpResponse(stream_run_events(run.id, _parse_after(request)), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


async def web_run_events(request, pk: int):
    return await _events_view(request, pk, api_settings.DEFAULT_AUTHENTICATION_CLASSES)


async def pipeline_session_run_events(request, run_id: int):
    from .services.pipeline_sessions import pipeline_session_service

    if request.method != "GET":
        return JsonResponse({"error": "只支持 GET。", "code": "invalid"}, status=405)
    user = await sync_to_async(_authenticate)(request, api_settings.DEFAULT_AUTHENTICATION_CLASSES)
    if user is None:
        return _unauthorized()
    try:
        run = await sync_to_async(pipeline_session_service.authorize_run_stream)(user, run_id)
    except AgentRunError as exc:
        return _error(exc)
    response = StreamingHttpResponse(
        stream_run_events(run.id, _parse_after(request)),
        content_type="text/event-stream",
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


async def public_run_events(request, pk: int):
    return await _events_view(request, pk, [PersonalAccessTokenAuthentication])


def _invoke_result(run_id: int, session_id: int) -> dict[str, Any]:
    run = AgentRun.objects.select_related("session").get(id=run_id)
    payload: dict[str, Any] = {"run": serialize_run(run), "session": serialize_session(run.session)}
    if run.assistant_message_id:
        message = ChatMessage.objects.filter(id=run.assistant_message_id).first()
        if message is not None:
            payload["message"] = serialize_message(message)
    return payload


def _run_status(run_id: int) -> str:
    return AgentRun.objects.filter(id=run_id).values_list("status", flat=True).first() or ""


async def public_invoke(request):
    if request.method != "POST":
        return JsonResponse({"error": "只支持 POST。", "code": "invalid"}, status=405)
    user = await sync_to_async(_authenticate)(request, [PersonalAccessTokenAuthentication])
    if user is None:
        return _unauthorized()
    try:
        data = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return JsonResponse({"error": "请求体必须是 JSON。", "code": "invalid"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "请求体必须是 JSON 对象。", "code": "invalid"}, status=400)
    try:
        wait_seconds = float(data.get("wait_seconds", DEFAULT_WAIT_SECONDS))
    except (TypeError, ValueError):
        return JsonResponse({"error": "wait_seconds 必须是数字。", "code": "invalid"}, status=400)
    wait_seconds = min(max(wait_seconds, 0.0), MAX_WAIT_SECONDS)
    try:
        run, session = await sync_to_async(runtime_service.start_run)(
            **parse_start_run_payload(data, user=user, source="api"),
        )
    except AgentRunError as exc:
        return _error(exc)

    waker = _Waker(run.id)
    await waker.open()
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            status = await sync_to_async(_run_status)(run.id)
            if status in AgentRun.TERMINAL_STATUSES:
                return JsonResponse(await sync_to_async(_invoke_result)(run.id, session.id), status=200)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await waker.wait(min(1.0, remaining))
    finally:
        await waker.close()
    return JsonResponse(await sync_to_async(_invoke_result)(run.id, session.id), status=202)


# Django 4.2 的 csrf_exempt 装饰器会把 async 视图包成 sync，这里直接设置属性。
# 这些接口只接受 Authorization 头里的 JWT / PAT，不依赖 Cookie。
for _view in (web_run_events, pipeline_session_run_events, public_run_events, public_invoke):
    _view.csrf_exempt = True
