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
