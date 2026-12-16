from __future__ import annotations

import logging
import threading
from datetime import timedelta

from django.db import close_old_connections
from django.utils import timezone

from .models import AgentRun, AgentRunEvent

logger = logging.getLogger("django")

SCAN_INTERVAL_SECONDS = 30
HEARTBEAT_TIMEOUT_SECONDS = 90
QUEUED_TIMEOUT_SECONDS = 600
EVENT_RETENTION_HOURS = 24
EVENT_CLEANUP_INTERVAL_SECONDS = 3600


def reap_orphan_runs(now=None) -> list[int]:
    from .services.runtime import _cancel_on_runner, finish_run

    now = now or timezone.now()
    reaped: list[int] = []
    stale_running = AgentRun.objects.filter(
        status=AgentRun.STATUS_RUNNING,
        heartbeat_at__lt=now - timedelta(seconds=HEARTBEAT_TIMEOUT_SECONDS),
    ).values_list("id", flat=True)
    for run_id in list(stale_running):
        if finish_run(run_id, status=AgentRun.STATUS_FAILED, error="执行节点丢失（worker_lost），运行已终止。"):
            _cancel_on_runner(run_id)
            reaped.append(run_id)
    stale_queued = AgentRun.objects.filter(
        status=AgentRun.STATUS_QUEUED,
        created_at__lt=now - timedelta(seconds=QUEUED_TIMEOUT_SECONDS),
    ).values_list("id", flat=True)
    for run_id in list(stale_queued):
        if finish_run(run_id, status=AgentRun.STATUS_FAILED, error="排队超时，没有可用的执行节点。"):
            reaped.append(run_id)
    if reaped:
        logger.warning("AI run reaper reclaimed runs: %s", reaped)
    return reaped


def cleanup_old_events(now=None) -> int:
    now = now or timezone.now()
    deleted, _ = AgentRunEvent.objects.filter(
        run__status__in=AgentRun.TERMINAL_STATUSES,
        run__finished_at__lt=now - timedelta(hours=EVENT_RETENTION_HOURS),
    ).delete()
    return deleted


def run_reaper(stop_event: threading.Event) -> None:
    last_cleanup = 0.0
    elapsed = 0.0
    while not stop_event.is_set():
        try:
            close_old_connections()
            reap_orphan_runs()
            if elapsed - last_cleanup >= EVENT_CLEANUP_INTERVAL_SECONDS or last_cleanup == 0.0:
                cleanup_old_events()
                last_cleanup = elapsed or 1.0
        except Exception:
            logger.exception("AI run reaper iteration failed")
        finally:
            close_old_connections()
        stop_event.wait(SCAN_INTERVAL_SECONDS)
        elapsed += SCAN_INTERVAL_SECONDS
