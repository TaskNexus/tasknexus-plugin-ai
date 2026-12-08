from celery import shared_task


@shared_task(
    name="ai.execute_agent_run",
    acks_late=False,
    reject_on_worker_lost=False,
    ignore_result=True,
)
def execute_agent_run(run_id: int) -> None:
    """acks_late=False：worker 重启或运行超过 Redis visibility_timeout 时不会被重新投递再跑一次。"""
    from .services.executor import execute_agent_run as run

    run(int(run_id))
