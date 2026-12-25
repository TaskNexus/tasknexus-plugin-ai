from celery import shared_task


@shared_task(
    name="ai.execute_agent_run",
    acks_late=False,
    reject_on_worker_lost=False,
    ignore_result=True,
)
def execute_agent_run(run_id: int) -> None:
    from .services.executor import execute_agent_run as run

    run(int(run_id))


@shared_task(
    name="ai.resume_agent_run",
    acks_late=False,
    reject_on_worker_lost=False,
    ignore_result=True,
)
def resume_agent_run(run_id: int, expected_epoch: int) -> None:
    from .services.executor import resume_agent_run as resume

    resume(int(run_id), int(expected_epoch))


@shared_task(
    name="ai.reap_orphan_runs",
    ignore_result=True,
)
def reap_orphan_runs_task() -> None:
    from plugin_system.sdk.periodic import run_plugin_periodic_task
    from .reaper import reap_orphan_runs

    run_plugin_periodic_task(
        "ai",
        "reap_orphan_runs",
        lock_timeout=25,
        handler=reap_orphan_runs,
    )


@shared_task(
    name="ai.cleanup_old_events",
    ignore_result=True,
)
def cleanup_old_events_task() -> None:
    from plugin_system.sdk.periodic import run_plugin_periodic_task
    from .reaper import cleanup_old_events

    run_plugin_periodic_task(
        "ai",
        "cleanup_old_events",
        lock_timeout=300,
        handler=cleanup_old_events,
    )
