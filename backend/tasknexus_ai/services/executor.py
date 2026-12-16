"""在 Celery worker 中执行一次 AgentRun。

防重复：开头用条件更新 queued → running，更新 0 行（重复投递、已取消、已被回收）直接退出。
心跳：独立线程每 HEARTBEAT_SECONDS 刷新 heartbeat_at，并在 cancel_requested 时通知 Transport 终止。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from django.db import close_old_connections, connection
from django.utils import timezone

from plugin_system.crypto import decrypt_secret

from ..config_schema import (
    AgentConfigError,
    get_execution_config,
    project_allows_workspace_dangerous_mode,
    resolve_project_agent,
)
from ..events import RunEventWriter, publish_run_update
from ..models import AgentRun, AiMachineAccount, ChatMessage, ChatSession
from ..runners import TransportBusy, TransportError, get_transport, parse_client_agent_target
from .machine_accounts import (
    AI_SANDBOX_WORKSPACE,
    account_home_mode,
    is_vpn_healthy,
    resolve_account_env,
)
from .safety import find_dangerous_workspace_mode_reason

logger = logging.getLogger("django")

HEARTBEAT_SECONDS = 10
STDERR_TAIL_CHARS = 16 * 1024
EVENT_TYPES = ("session", "delta", "thought", "tool_call", "tool_result", "message", "usage", "error")


def claim_run(run_id: int) -> bool:
    now = timezone.now()
    return bool(
        AgentRun.objects.filter(id=run_id, status=AgentRun.STATUS_QUEUED, cancel_requested=False).update(
            status=AgentRun.STATUS_RUNNING,
            started_at=now,
            heartbeat_at=now,
        )
    )


class _Heartbeat(threading.Thread):
    def __init__(self, run_id: int, transport, interval: float = HEARTBEAT_SECONDS):
        super().__init__(name=f"ai-run-heartbeat-{run_id}", daemon=True)
        self.run_id = run_id
        self.transport = transport
        self.interval = interval
        self._stop_event = threading.Event()
        self.cancel_sent = False

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        try:
            while not self._stop_event.wait(self.interval):
                try:
                    AgentRun.objects.filter(id=self.run_id, status=AgentRun.STATUS_RUNNING).update(
                        heartbeat_at=timezone.now()
                    )
                    cancel_requested = (
                        AgentRun.objects.filter(id=self.run_id).values_list("cancel_requested", flat=True).first()
                    )
                except Exception:
                    logger.exception("AI run %s heartbeat db error", self.run_id)
                    close_old_connections()
                    continue
                if cancel_requested and not self.cancel_sent:
                    self.cancel_sent = True
                    try:
                        self.transport.cancel(str(self.run_id))
                    except Exception:
                        logger.warning("AI run %s cancel from heartbeat failed", self.run_id, exc_info=True)
        finally:
            connection.close()


class _Collector:
    """把 provider 事件整理成最终的助手消息。"""

    def __init__(self) -> None:
        self.deltas: list[str] = []
        self.thoughts: list[str] = []
        self.message_text: str | None = None
        self.tool_calls: list[dict[str, Any]] = []
        self._tool_index: dict[str, dict[str, Any]] = {}
        self.usage: dict[str, Any] = {}
        self.errors: list[str] = []
        self.native_session_id = ""

    def add(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "session":
            if not self.native_session_id:
                self.native_session_id = str(event.get("native_session_id") or "")
        elif event_type == "delta":
            self.deltas.append(str(event.get("text") or ""))
        elif event_type == "thought":
            self.thoughts.append(str(event.get("text") or ""))
        elif event_type == "message":
            self.message_text = str(event.get("text") or "")
        elif event_type == "tool_call":
            item = {
                "id": str(event.get("id") or ""),
                "name": str(event.get("name") or ""),
                "input": event.get("input"),
                "output": None,
                "is_error": False,
            }
            self.tool_calls.append(item)
            if item["id"]:
                self._tool_index[item["id"]] = item
        elif event_type == "tool_result":
            item = self._tool_index.get(str(event.get("id") or ""))
            if item is None:
                item = {"id": str(event.get("id") or ""), "name": "", "input": None, "output": None, "is_error": False}
                self.tool_calls.append(item)
            item["output"] = event.get("output")
            item["is_error"] = bool(event.get("is_error"))
        elif event_type == "usage":
            self.usage.update({key: value for key, value in event.items() if key != "type" and value is not None})
        elif event_type == "error":
            self.errors.append(str(event.get("message") or ""))

    @property
    def text(self) -> str:
        joined = "".join(self.deltas)
        message_text = self.message_text or ""
        if not joined.strip():
            return message_text
        if message_text:
            if message_text.startswith(joined) and len(message_text) > len(joined):
                return message_text
            last_delta = self.deltas[-1]
            stripped_tail = last_delta.lstrip("\r\n")
            if stripped_tail and message_text.startswith(stripped_tail) and len(message_text) > len(stripped_tail):
                leading_whitespace = last_delta[: len(last_delta) - len(stripped_tail)]
                return "".join(self.deltas[:-1]) + leading_whitespace + message_text
        return joined


def _payload(event: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in event.items() if key != "type"}


def _safe_provider_events(callable_, *args) -> list[dict[str, Any]]:
    try:
        events = callable_(*args) or []
    except Exception as exc:
        logger.exception("AI provider callback failed")
        return [{"type": "error", "message": f"解析输出失败：{exc}"}]
    return [event for event in events if isinstance(event, dict) and event.get("type") in EVENT_TYPES]


def execute_agent_run(run_id: int) -> None:
    # 数据库连接的生命周期由 Celery 的 Django fixup 在任务前后处理
    if not claim_run(run_id):
        logger.info("AI run %s not claimable (duplicate delivery, cancelled or reaped)", run_id)
        return

    run = AgentRun.objects.select_related("session", "user_message").get(id=run_id)
    session: ChatSession = run.session
    writer = RunEventWriter(run)
    writer.add("status", {"status": AgentRun.STATUS_RUNNING})
    collector = _Collector()
    heartbeat: _Heartbeat | None = None
    exit_info: dict[str, Any] = {}
    transport_error = ""
    stderr_tail = ""

    try:
        agent = resolve_project_agent(run.project_id, run.agent_id)
        if agent.provider is None or not agent.available:
            raise AgentConfigError(agent.unavailable_reason or "厂商插件未启用。")
        provider = agent.provider
        prompt = run.user_message.content if run.user_message else ""
        caller_meta = run.caller_meta if isinstance(run.caller_meta, dict) else {}
        prompt_prefix = str(caller_meta.get("_prompt_prefix") or "").strip()
        if prompt_prefix:
            prompt = f"{prompt_prefix}\n\n{prompt}"

        parsed_target = parse_client_agent_target(run.execution_target)
        if parsed_target is None:
            raise AgentConfigError("无效的执行目标，仅支持通过 TaskNexus Agent 执行。")
        client_agent_id, workspace_name = parsed_target
        account = AiMachineAccount.objects.filter(
            client_agent_id=client_agent_id,
            provider_key=agent.provider_key,
        ).first()
        if account is None:
            raise AgentConfigError(f"构建机 #{client_agent_id} 未配置厂商 {agent.provider_key} 的 AI 账号。")
        if account.egress == AiMachineAccount.EGRESS_VPN:
            healthy, reason = is_vpn_healthy(client_agent_id)
            if not healthy:
                raise AgentConfigError(reason)

        runtime_dir = "__TN_RUNTIME_DIR__"
        mcp_servers: list[dict[str, Any]] = []
        if run.runtime_secrets_encrypted:
            runtime_payload = json.loads(decrypt_secret(run.runtime_secrets_encrypted))
            mcp_servers = list(runtime_payload.get("mcp_servers") or [])
        effective_options = dict(agent.options)
        if isinstance(run.options, dict) and run.options:
            effective_options.update(run.options)
        is_trusted_autotest = bool(caller_meta.get("_trusted_internal")) and run.source == "autotest"
        if not is_trusted_autotest:
            dangerous_reason = find_dangerous_workspace_mode_reason(agent.metadata, options=effective_options)
            if dangerous_reason and not project_allows_workspace_dangerous_mode(run.project_id):
                raise AgentConfigError(
                    f"当前项目未开启「允许在构建机上使用高权限模式」，禁止使用高权限选项（{dangerous_reason}）。"
                )
        request = {
            "prompt": prompt,
            "executable": agent.executable,
            "model": run.model or "",
            "native_session_id": session.native_session_id or "",
            "extra_args": list(agent.extra_args),
            "options": effective_options,
            "mcp_servers": mcp_servers,
            "runtime_dir": runtime_dir,
        }
        try:
            command = provider.build_command(request) or {}
        except ValueError as exc:
            raise AgentConfigError(f"Agent 配置无效：{exc}")
        argv = [str(item) for item in command.get("argv") or []]
        if not argv:
            raise AgentConfigError("厂商插件没有返回命令。")
        stdin = command.get("stdin")
        run_env = dict(agent.env)
        run_env.update(resolve_account_env(account))
        extra_command_env = command.get("env") or {}
        if isinstance(extra_command_env, dict):
            run_env.update({str(key): str(value) for key, value in extra_command_env.items()})
        temp_files = list(command.get("temp_files") or [])
        state = provider.create_parse_state() or {}

        execution = get_execution_config()
        override_timeout = caller_meta.get("timeout_seconds")
        effective_timeout = (
            min(int(override_timeout), execution["max_timeout_seconds"])
            if override_timeout
            else agent.timeout_seconds
        )
        cwd_mode = "session_sandbox" if workspace_name == AI_SANDBOX_WORKSPACE else "workspace"
        home_mode = account_home_mode(account)
        transport = get_transport(
            execution,
            run.execution_target,
            context={
                "workspace_id": caller_meta.get("workspace_id"),
                "pipeline_id": caller_meta.get("pipeline_id", ""),
                "session_id": session.id,
                "provider_key": agent.provider_key,
                "cwd_mode": cwd_mode,
                "home_mode": home_mode,
            },
        )
        heartbeat = _Heartbeat(run.id, transport)
        heartbeat.start()
        run_kwargs: dict[str, Any] = {
            "run_id": str(run.id),
            "argv": argv,
            "stdin": stdin if stdin is None else str(stdin),
            "cwd": "",
            "home": home_mode,
            "env": run_env,
            "timeout_seconds": effective_timeout,
        }
        if temp_files:
            run_kwargs["temp_files"] = temp_files
        for item in transport.run(**run_kwargs):
            item_type = item.get("type")
            if item_type == "stdout":
                for event in _safe_provider_events(provider.parse_stdout_line, str(item.get("line") or ""), state):
                    _handle_event(event, session, collector, writer)
            elif item_type == "stderr":
                stderr_tail = (stderr_tail + str(item.get("line") or "") + "\n")[-STDERR_TAIL_CHARS:]
            elif item_type == "exit":
                exit_info = item
            elif item_type == "error":
                transport_error = str(item.get("message") or "")
        stderr_text = str(exit_info.get("stderr_tail") or stderr_tail)
        return_code = exit_info.get("return_code")
        for event in _safe_provider_events(
            provider.finalize,
            int(return_code) if return_code is not None else -1,
            stderr_text,
            state,
        ):
            _handle_event(event, session, collector, writer)
    except TransportBusy as exc:
        transport_error = f"构建机代理并发已满：{exc}"
    except TransportError as exc:
        transport_error = f"构建机代理调用失败：{exc}"
    except AgentConfigError as exc:
        transport_error = str(exc)
    except Exception as exc:
        logger.exception("AI run %s crashed", run_id)
        transport_error = f"运行异常：{exc}"
    finally:
        if heartbeat is not None:
            heartbeat.stop()

    _complete(run, session, collector, writer, exit_info, transport_error)


def _handle_event(event: dict[str, Any], session: ChatSession, collector: _Collector, writer: RunEventWriter) -> None:
    collector.add(event)
    if event["type"] == "session":
        native_id = str(event.get("native_session_id") or "")
        if native_id and not session.native_session_id:
            session.native_session_id = native_id
            ChatSession.objects.filter(id=session.id, native_session_id="").update(native_session_id=native_id)
    writer.add(event["type"], _payload(event))


def _complete(
    run: AgentRun,
    session: ChatSession,
    collector: _Collector,
    writer: RunEventWriter,
    exit_info: dict[str, Any],
    transport_error: str,
) -> None:
    run.refresh_from_db(fields=["cancel_requested", "status"])
    return_code = exit_info.get("return_code")
    already_emitted = False
    if exit_info.get("cancelled") or run.cancel_requested:
        status, error = AgentRun.STATUS_CANCELLED, "已取消。"
    elif exit_info.get("timed_out"):
        status, error = AgentRun.STATUS_TIMEOUT, "运行超时，已终止。"
    elif transport_error:
        status, error = AgentRun.STATUS_FAILED, transport_error
    elif return_code not in (0, None) or collector.errors:
        status = AgentRun.STATUS_FAILED
        emitted_errors = [item for item in collector.errors if item]
        if emitted_errors:
            error = "\n".join(emitted_errors)
            already_emitted = True
        else:
            error = f"进程退出码 {return_code}。"
    elif return_code is None:
        status, error = AgentRun.STATUS_FAILED, "构建机代理没有返回退出信息。"
    else:
        status, error = AgentRun.STATUS_SUCCEEDED, ""

    if error and status != AgentRun.STATUS_SUCCEEDED and not already_emitted:
        writer.add("error", {"message": error})
    writer.flush()

    text = collector.text
    metadata = {
        "run_id": run.id,
        "tool_calls": collector.tool_calls,
        "thoughts": "".join(collector.thoughts),
        "usage": collector.usage,
        "native_session_id": session.native_session_id or collector.native_session_id,
        "status": status,
    }
    caller_meta = run.caller_meta if isinstance(run.caller_meta, dict) else {}
    citations = caller_meta.get("_citations")
    if isinstance(citations, list) and citations:
        metadata["citations"] = citations
    if text.strip():
        message = ChatMessage.objects.create(session=session, role="assistant", content=text, metadata=metadata)
    else:
        message = ChatMessage.objects.create(session=session, role="error", content=error or "没有输出。", metadata=metadata)

    updated = AgentRun.objects.filter(id=run.id, status=AgentRun.STATUS_RUNNING).update(
        status=status,
        error=error,
        exit_code=return_code if isinstance(return_code, int) else None,
        usage=collector.usage,
        assistant_message=message,
        runtime_secrets_encrypted="",
        finished_at=timezone.now(),
        heartbeat_at=timezone.now(),
    )
    if not updated:
        AgentRun.objects.filter(id=run.id).update(assistant_message=message, runtime_secrets_encrypted="")
    from .runtime import cleanup_run_resources

    cleanup_run_resources(run.caller_meta)
    ChatSession.objects.filter(id=session.id).update(updated_at=timezone.now())
    publish_run_update(run.id, writer.seq)
