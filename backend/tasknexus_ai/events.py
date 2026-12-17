"""运行事件：合并写库与 Redis 唤醒。

- worker 是一个运行的唯一写入方，seq 在内存中递增。
- delta / thought 在内存中合并，每 FLUSH_INTERVAL_SECONDS 批量写一次；其它事件立即落库。
- 每次落库后向 tasknexus:ai:run:<id> 发布一条消息，SSE 收到后从数据库读取新事件；SSE 另有轮询兜底。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from django.db import transaction
from django.utils import timezone

from .models import AgentRun, AgentRunEvent

logger = logging.getLogger("django")

CHANNEL_PREFIX = "tasknexus:ai:run:"
FLUSH_INTERVAL_SECONDS = 0.2
MERGEABLE_TYPES = ("delta", "thought")
MAX_MERGED_TEXT = 16 * 1024


def run_channel(run_id: int | str) -> str:
    return f"{CHANNEL_PREFIX}{run_id}"


def get_redis_url() -> str:
    from django.conf import settings

    caches = getattr(settings, "CACHES", {}) or {}
    location = (caches.get("default") or {}).get("LOCATION") or ""
    if isinstance(location, (list, tuple)):
        location = location[0] if location else ""
    location = str(location)
    return location if location.startswith(("redis://", "rediss://", "unix://")) else ""


def publish_run_update(run_id: int, seq: int) -> None:
    """尽力而为：Redis 不可用时 SSE 依靠轮询兜底。"""
    if not get_redis_url():
        return
    try:
        from django_redis import get_redis_connection

        get_redis_connection("default").publish(run_channel(run_id), str(seq))
    except Exception:
        logger.debug("AI run %s publish failed", run_id, exc_info=True)


class WorkerSupersededError(Exception):
    pass


class RunEventWriter:
    def __init__(
        self,
        run: AgentRun,
        *,
        flush_interval: float = FLUSH_INTERVAL_SECONDS,
        expected_epoch: int | None = None,
        initial_event_index: int = 0,
    ):
        self.run_id = run.id
        self.seq = run.last_seq
        self.flush_interval = flush_interval
        self.expected_epoch = expected_epoch
        self.event_index = int(initial_event_index)
        self._pending: list[tuple[str, dict[str, Any]]] = []
        self._last_flush = time.monotonic()
        self.flush_count = 0

    def add(self, event_type: str, payload: dict[str, Any], *, event_index: int | None = None) -> None:
        if event_index is not None and event_index > self.event_index:
            self.event_index = int(event_index)
        if event_type in MERGEABLE_TYPES:
            text = str(payload.get("text") or "")
            if not text:
                return
            if self._pending and self._pending[-1][0] == event_type:
                merged = self._pending[-1][1]
                if len(merged.get("text", "")) + len(text) <= MAX_MERGED_TEXT:
                    merged["text"] = merged.get("text", "") + text
                    self._maybe_flush()
                    return
            self._pending.append((event_type, {"text": text}))
            self._maybe_flush()
            return
        self._pending.append((event_type, dict(payload)))
        self.flush()

    def _maybe_flush(self) -> None:
        if time.monotonic() - self._last_flush >= self.flush_interval:
            self.flush()

    def flush(self) -> None:
        self._last_flush = time.monotonic()
        if not self._pending:
            return
        pending = self._pending
        self._pending = []
        with transaction.atomic():
            locked = (
                AgentRun.objects.select_for_update()
                .only("id", "status", "last_seq", "caller_meta")
                .filter(id=self.run_id)
                .first()
            )
            if locked is None:
                return
            current_meta = dict(locked.caller_meta) if isinstance(locked.caller_meta, dict) else {}
            if self.expected_epoch is not None:
                if locked.status != AgentRun.STATUS_RUNNING:
                    raise WorkerSupersededError("运行已结束，停止写入事件。")
                if int(current_meta.get("_worker_epoch") or 0) != self.expected_epoch:
                    raise WorkerSupersededError("运行已被新的执行节点接管。")
            next_seq = max(self.seq, int(locked.last_seq or 0))
            rows = []
            for event_type, payload in pending:
                next_seq += 1
                rows.append(AgentRunEvent(run_id=self.run_id, seq=next_seq, type=event_type, payload=payload))
            AgentRunEvent.objects.bulk_create(rows)
            update_kwargs: dict[str, Any] = {
                "last_seq": next_seq,
                "heartbeat_at": timezone.now(),
            }
            if self.event_index > int(current_meta.get("_flushed_event_index") or 0):
                current_meta["_flushed_event_index"] = self.event_index
                update_kwargs["caller_meta"] = current_meta
            AgentRun.objects.filter(id=self.run_id).update(**update_kwargs)
            self.seq = next_seq
        self.flush_count += 1
        publish_run_update(self.run_id, self.seq)


def serialize_event(event: AgentRunEvent) -> dict[str, Any]:
    return {"seq": event.seq, "type": event.type, "payload": event.payload or {}}


def fetch_events_after(run_id: int, after_seq: int, limit: int = 500) -> list[dict[str, Any]]:
    return [
        serialize_event(event)
        for event in AgentRunEvent.objects.filter(run_id=run_id, seq__gt=after_seq).order_by("seq")[:limit]
    ]
