from __future__ import annotations

import logging
import threading
from datetime import timedelta

from django.db import close_old_connections, transaction
from django.utils import timezone

from .models import AgentRun, AgentRunEvent
from .runners import CLIENT_AGENT_TARGET_PREFIX, get_transport

logger = logging.getLogger("django")

SCAN_INTERVAL_SECONDS = 30
HEARTBEAT_TIMEOUT_SECONDS = 90
QUEUED_TIMEOUT_SECONDS = 600
EVENT_RETENTION_HOURS = 24
EVENT_CLEANUP_INTERVAL_SECONDS = 3600
MAX_RESUME_ATTEMPTS = 5
RESUMABLE_ACTIVE_TASK_STATUSES = frozenset({"PENDING", "DISPATCHED", "RUNNING"})
RESUMABLE_TERMINAL_TASK_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT"})


def _is_remote_task_resumable(stream_state: dict | None) -> bool:
    if not isinstance(stream_state, dict):
        return False
    task_status = str(stream_state.get("status") or "").upper()
    agent_status = str(stream_state.get("agent_status") or "").upper()
    stream_length = int(stream_state.get("stream_length") or 0)
    if task_status in RESUMABLE_ACTIVE_TASK_STATUSES:
        if task_status == "PENDING" and agent_status != "ONLINE":
            return False
        return True
    if task_status in RESUMABLE_TERMINAL_TASK_STATUSES and stream_length > 0:
        return True
    return False


def _try_resume_orphan_run(run_id: int, *, now, stale_cutoff) -> bool:
    from .tasks import resume_agent_run

    snapshot = (
        AgentRun.objects.filter(
            id=run_id,
            status=AgentRun.STATUS_RUNNING,
            heartbeat_at__lt=stale_cutoff,
            cancel_requested=False,
        )
        .values("execution_target", "caller_meta")
        .first()
    )
    if not snapshot:
        return False
    target = str(snapshot.get("execution_target") or "")
    if not target.startswith(CLIENT_AGENT_TARGET_PREFIX):
        return False
    meta = snapshot.get("caller_meta") if isinstance(snapshot.get("caller_meta"), dict) else {}
    raw_task_id = meta.get("_agent_task_id")
    if not raw_task_id:
        return False
    if int(meta.get("_resume_count") or 0) >= MAX_RESUME_ATTEMPTS:
        return False
    try:
        transport = get_transport({}, target)
        stream_state = transport.get_task_stream_state(int(raw_task_id))
    except Exception:
        logger.warning("AI run %s remote stream state check failed", run_id, exc_info=True)
        return False
    if not _is_remote_task_resumable(stream_state):
        return False

    new_epoch = 0
    attempt = 0
    with transaction.atomic():
        locked = (
            AgentRun.objects.select_for_update()
            .filter(
                id=run_id,
                status=AgentRun.STATUS_RUNNING,
                heartbeat_at__lt=stale_cutoff,
                cancel_requested=False,
            )
            .first()
        )
        if locked is None:
            return False
        locked_meta = dict(locked.caller_meta) if isinstance(locked.caller_meta, dict) else {}
        if not locked_meta.get("_agent_task_id"):
            return False
        resume_count = int(locked_meta.get("_resume_count") or 0)
        if resume_count >= MAX_RESUME_ATTEMPTS:
            return False
        new_epoch = int(locked_meta.get("_worker_epoch") or 1) + 1
        attempt = resume_count + 1
        locked_meta["_worker_epoch"] = new_epoch
        locked_meta["_resume_count"] = attempt
        AgentRun.objects.filter(id=locked.id).update(
            caller_meta=locked_meta,
            heartbeat_at=now,
        )
        transaction.on_commit(lambda rid=locked.id, ep=new_epoch: resume_agent_run.delay(rid, ep))

    logger.warning(
        "AI run %s heartbeat stale; resuming agent_task %s (epoch=%s, attempt=%s)",
        run_id,
        raw_task_id,
        new_epoch,
        attempt,
    )
    return True


def reap_orphan_runs(now=None) -> list[int]:
    from .services.runtime import _cancel_on_runner, finish_run

    now = now or timezone.now()
    stale_cutoff = now - timedelta(seconds=HEARTBEAT_TIMEOUT_SECONDS)
    reaped: list[int] = []
    stale_running = AgentRun.objects.filter(
        status=AgentRun.STATUS_RUNNING,
        heartbeat_at__lt=stale_cutoff,
    ).values_list("id", flat=True)
    for run_id in list(stale_running):
        if _try_resume_orphan_run(run_id, now=now, stale_cutoff=stale_cutoff):
            continue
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
