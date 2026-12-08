"""底座插件测试。在宿主环境中通过 TASKNEXUS_DEV_PLUGINS 加载插件后运行：

    TASKNEXUS_DEV_PLUGINS=/plugins/tasknexus-plugin-ai python manage.py test tasknexus_ai
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from plugin_system.crypto import decrypt_secret, encrypt_secret
from plugin_system.models import PluginGlobalConfig
from plugin_system.sdk.services import register_service, unregister_service
from projects.models import Project, ProjectMember, ProjectPluginConfig
from users.models import User
from users.personal_access_tokens import create_personal_access_token

from .config_schema import (
    SECRET_MASK,
    AgentConfigError,
    normalize_global_config,
    normalize_project_config,
    resolve_project_agent,
    serialize_global_config,
)
from .events import RunEventWriter
from .models import AgentRun, AgentRunEvent, ChatMessage, ChatSession
from .reaper import reap_orphan_runs
from .services import AgentRunError, runtime_service
from .services import executor as executor_module
from .stream_views import stream_run_events


class FakeProvider:
    def __init__(self):
        self.requests = []

    def get_metadata(self):
        return {
            "provider": "fake",
            "display_name": "Fake CLI",
            "default_executable": "fake-cli",
            "supports_native_session": True,
            "supports_model_override": True,
            "suggested_models": ["m1"],
            "secret_env_keys": ["FAKE_API_KEY"],
            "option_fields": [
                {
                    "key": "mode",
                    "type": "select",
                    "choices": [{"value": "safe"}, {"value": "yolo"}],
                    "default": "safe",
                    "dangerous_values": ["yolo"],
                }
            ],
        }

    def create_parse_state(self):
        return {}

    def build_command(self, request):
        self.requests.append(dict(request))
        argv = [request["executable"], "--json"]
        if request["native_session_id"]:
            argv += ["--resume", request["native_session_id"]]
        return {"argv": argv, "stdin": request["prompt"]}

    def parse_stdout_line(self, line, state):
        kind, _, rest = line.partition(":")
        if kind == "session":
            return [{"type": "session", "native_session_id": rest}]
        if kind == "delta":
            return [{"type": "delta", "text": rest}]
        if kind == "tool":
            return [{"type": "tool_call", "id": "t1", "name": rest, "input": {}}]
        if kind == "result":
            return [{"type": "tool_result", "id": "t1", "output": rest, "is_error": False}]
        if kind == "usage":
            return [{"type": "usage", "input_tokens": 3, "output_tokens": int(rest)}]
        if kind == "message":
            return [{"type": "message", "text": rest}]
        return []

    def finalize(self, return_code, stderr_text, state):
        if return_code != 0:
            return [{"type": "error", "message": stderr_text or f"exit {return_code}"}]
        return []

    def build_version_command(self, executable):
        return [executable, "--version"]


class FakeTransport:
    def __init__(self, lines=None, exit_info=None):
        # message 只是最后一段回答，正文应以 delta 拼接为准
        self.lines = lines if lines is not None else ["session:native-1", "delta:Hel", "delta:lo", "message:lo", "usage:5"]
        self.exit_info = exit_info or {"type": "exit", "return_code": 0, "timed_out": False, "cancelled": False, "stderr_tail": ""}
        self.calls = []
        self.cancelled = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        yield {"type": "started", "pid": 1}
        for line in self.lines:
            yield {"type": "stdout", "line": line}
        yield dict(self.exit_info)

    def cancel(self, run_id):
        self.cancelled.append(run_id)
        return True

    def check(self, **kwargs):
        return {"ok": True, "return_code": 0, "stdout": "fake 1.0\n", "stderr": "", "error": ""}


class AiTestMixin:
    def setUp(self):
        super().setUp()
        self.provider = FakeProvider()
        register_service("ai.provider.fake", self.provider)
        self.addCleanup(unregister_service, "ai.provider.fake")
        self.owner = User.objects.create_user(username="ai_owner", password="pwd", platform_role="OWNER")
        self.dev = User.objects.create_user(username="ai_dev", password="pwd", platform_role="DEVELOPER")
        self.reporter = User.objects.create_user(username="ai_reporter", password="pwd", platform_role="DEVELOPER")
        self.project = Project.objects.create(name="AiProj", description="", created_by=self.owner)
        ProjectMember.objects.create(project=self.project, user=self.dev, role="DEVELOPER")
        ProjectMember.objects.create(project=self.project, user=self.reporter, role="REPORTER")
        self.save_global(
            {
                "execution": {"mode": "remote_runner", "runner_url": "http://runner:8790", "runner_token": "tok"},
                "agents": [
                    {
                        "id": "fake-main",
                        "name": "Fake",
                        "provider": "fake",
                        "available_models": ["m1", "m2"],
                        "default_model": "m1",
                        "env": {"FOO": "bar"},
                        "secret_env": {"FAKE_API_KEY": "global-key"},
                        "options": {"mode": "yolo"},
                    }
                ],
            }
        )
        self.transport = FakeTransport()
        for target in ("tasknexus_ai.services.executor.get_transport", "tasknexus_ai.services.runtime.get_transport"):
            patcher = patch(target, return_value=self.transport)
            patcher.start()
            self.addCleanup(patcher.stop)
        enqueue = patch(
            "tasknexus_ai.tasks.execute_agent_run.apply_async",
            side_effect=lambda args, **kwargs: executor_module.execute_agent_run(args[0]),
        )
        enqueue.start()
        self.addCleanup(enqueue.stop)

    def save_global(self, raw, existing_secrets=None):
        config, secrets = normalize_global_config(raw, existing_secrets or {})
        PluginGlobalConfig.objects.update_or_create(plugin_id="ai", defaults={"config": config, "secrets": secrets})
        return config, secrets

    def start(self, user=None, **kwargs):
        kwargs.setdefault("project_id", self.project.id)
        kwargs.setdefault("prompt", "hello")
        with self.captureOnCommitCallbacks(execute=True):
            run, session = runtime_service.start_run(user=user or self.dev, **kwargs)
        run.refresh_from_db()
        session.refresh_from_db()
        return run, session


class ConfigTests(AiTestMixin, TestCase):
    def test_global_secrets_are_encrypted_masked_and_kept(self):
        record = PluginGlobalConfig.objects.get(plugin_id="ai")
        self.assertEqual(decrypt_secret(record.secrets["runner_token"]), "tok")
        serialized = serialize_global_config(record.config, record.secrets)
        self.assertEqual(serialized["execution"]["runner_token"], SECRET_MASK)
        self.assertEqual(serialized["agents"][0]["secret_env"], {"FAKE_API_KEY": SECRET_MASK})
        raw = dict(serialized)
        _, secrets = normalize_global_config(raw, record.secrets)
        self.assertEqual(secrets, record.secrets)

    def test_global_rejects_forbidden_env_and_unknown_secret_key(self):
        for agent_patch in ({"env": {"LD_PRELOAD": "/x.so"}}, {"env": {"PATH": "/tmp"}}, {"secret_env": {"OTHER": "x"}}):
            agent = {"id": "a", "provider": "fake", **agent_patch}
            with self.assertRaises(AgentConfigError):
                normalize_global_config({"agents": [agent]})

    def test_project_cannot_override_executable_env_or_options(self):
        for key in ("executable", "env", "extra_args", "options"):
            with self.assertRaises(AgentConfigError):
                normalize_project_config(self.project.id, {"agent_overrides": {"fake-main": {key: "x"}}})
        with self.assertRaises(AgentConfigError):
            normalize_project_config(self.project.id, {"executable": "/bin/sh"})

    def test_project_working_dir_must_stay_in_project_root(self):
        root = f"/data/workspaces/{self.project.id}"
        config, _ = normalize_project_config(self.project.id, {"agent_overrides": {"fake-main": {"working_dir": f"{root}/repo"}}})
        self.assertEqual(config["agent_overrides"]["fake-main"]["working_dir"], f"{root}/repo")
        for bad in ("/data/workspaces/999/repo", f"{root}/../other", "relative/dir", "/etc"):
            with self.assertRaises(AgentConfigError):
                normalize_project_config(self.project.id, {"agent_overrides": {"fake-main": {"working_dir": bad}}})

    def test_project_model_and_secret_rules(self):
        with self.assertRaises(AgentConfigError):
            normalize_project_config(self.project.id, {"agent_overrides": {"fake-main": {"default_model": "not-allowed"}}})
        with self.assertRaises(AgentConfigError):
            normalize_project_config(self.project.id, {"agent_overrides": {"fake-main": {"secret_env": {"OTHER": "x"}}}})
        config, secrets = normalize_project_config(
            self.project.id,
            {"agent_overrides": {"fake-main": {"default_model": "m2", "secret_env": {"FAKE_API_KEY": "proj-key"}}}},
        )
        ProjectPluginConfig.objects.create(project=self.project, plugin_id="ai", config=config, secrets=secrets)
        agent = resolve_project_agent(self.project.id, "fake-main")
        self.assertEqual(agent.default_model, "m2")
        self.assertEqual(agent.env["FAKE_API_KEY"], "proj-key")
        self.assertEqual(agent.env["FOO"], "bar")
        self.assertEqual(agent.working_dir, f"/data/workspaces/{self.project.id}")
        self.assertEqual(agent.home_dir, "/data/home/fake-main")

    def test_project_config_exposes_readonly_execution_fields_and_ignores_them_on_save(self):
        from .config_schema import serialize_project_config

        serialized = serialize_project_config({}, {})
        self.assertEqual(serialized["workspace_root"], "/data/workspaces")
        self.assertEqual(serialized["max_timeout_seconds"], 7200)
        config, _ = normalize_project_config(self.project.id, serialized)
        self.assertNotIn("workspace_root", config)

    def test_list_agents_without_project_returns_public_global_agents(self):
        from .services import registry_service

        agents = registry_service.list_agents(self.dev, None)
        self.assertEqual([agent["id"] for agent in agents], ["fake-main"])
        self.assertNotIn("env", agents[0])

    def test_unbound_agent_unavailable_when_not_inheriting(self):
        ProjectPluginConfig.objects.create(
            project=self.project, plugin_id="ai", config={"inherit_global_agents": False, "bound_agent_ids": []}, secrets={}
        )
        with self.assertRaises(AgentConfigError):
            resolve_project_agent(self.project.id, "fake-main")


class RunLifecycleTests(AiTestMixin, TestCase):
    def test_full_run_and_native_resume(self):
        run, session = self.start()
        self.assertEqual(run.status, AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(session.native_session_id, "native-1")
        self.assertEqual(session.working_dir, f"/data/workspaces/{self.project.id}")
        call = self.transport.calls[0]
        self.assertEqual(call["stdin"], "hello")
        self.assertEqual(call["env"]["FAKE_API_KEY"], "global-key")
        self.assertEqual(call["run_id"], str(run.id))
        reply = ChatMessage.objects.get(id=run.assistant_message_id)
        self.assertEqual(reply.content, "Hello")
        self.assertEqual(reply.metadata["usage"]["output_tokens"], 5)
        self.assertEqual(run.usage["output_tokens"], 5)
        self.assertEqual(self.provider.requests[0]["options"], {"mode": "yolo"})

        run2, _ = self.start(session_id=session.id, prompt="again")
        self.assertEqual(run2.status, AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(self.provider.requests[1]["native_session_id"], "native-1")
        self.assertEqual(self.transport.calls[1]["argv"][-2:], ["--resume", "native-1"])

    def test_message_only_output_is_used_when_no_deltas(self):
        self.transport.lines = ["message:only final"]
        run, _ = self.start()
        self.assertEqual(ChatMessage.objects.get(id=run.assistant_message_id).content, "only final")

    def test_duplicate_delivery_runs_once(self):
        run, _ = self.start()
        executor_module.execute_agent_run(run.id)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(ChatMessage.objects.filter(session=run.session, role="assistant").count(), 1)

    def test_failed_exit_records_error(self):
        self.transport.exit_info = {"type": "exit", "return_code": 2, "stderr_tail": "boom"}
        self.transport.lines = []
        run, _ = self.start()
        self.assertEqual(run.status, AgentRun.STATUS_FAILED)
        self.assertIn("boom", run.error)
        self.assertEqual(ChatMessage.objects.get(id=run.assistant_message_id).role, "error")

    def test_timeout_and_cancel_status_from_runner(self):
        self.transport.exit_info = {"type": "exit", "return_code": -9, "timed_out": True}
        run, _ = self.start()
        self.assertEqual(run.status, AgentRun.STATUS_TIMEOUT)
        self.transport.exit_info = {"type": "exit", "return_code": -15, "cancelled": True}
        run, _ = self.start()
        self.assertEqual(run.status, AgentRun.STATUS_CANCELLED)

    def test_reporter_cannot_run(self):
        with self.assertRaises(AgentRunError) as ctx:
            self.start(user=self.reporter)
        self.assertEqual(ctx.exception.status, 403)

    def test_session_busy_and_concurrency_limits(self):
        session = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        AgentRun.objects.create(
            session=session, user=self.dev, project_id=self.project.id, agent_id="fake-main", provider="fake", status="running"
        )
        with self.assertRaises(AgentRunError) as ctx:
            runtime_service.start_run(user=self.dev, project_id=self.project.id, prompt="x", session_id=session.id)
        self.assertEqual(ctx.exception.status, 409)

        other = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        AgentRun.objects.create(
            session=other, user=self.dev, project_id=self.project.id, agent_id="fake-main", provider="fake", status="queued"
        )
        with self.assertRaises(AgentRunError) as ctx:
            runtime_service.start_run(user=self.dev, project_id=self.project.id, prompt="x")
        self.assertEqual(ctx.exception.status, 429)

    def test_cancel_queued_and_running(self):
        session = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        queued = AgentRun.objects.create(
            session=session, user=self.dev, project_id=self.project.id, agent_id="fake-main", provider="fake"
        )
        self.assertEqual(runtime_service.cancel_run(user=self.dev, run_id=queued.id).status, AgentRun.STATUS_CANCELLED)
        running = AgentRun.objects.create(
            session=session, user=self.dev, project_id=self.project.id, agent_id="fake-main", provider="fake", status="running"
        )
        result = runtime_service.cancel_run(user=self.dev, run_id=running.id)
        self.assertTrue(result.cancel_requested)
        self.assertEqual(self.transport.cancelled, [str(running.id)])
        with self.assertRaises(AgentRunError):
            runtime_service.cancel_run(user=self.owner, run_id=running.id)

    def test_legacy_session_is_read_only(self):
        legacy = ChatSession.objects.create(user=self.dev, project_id=self.project.id)
        with self.assertRaises(AgentRunError):
            runtime_service.start_run(user=self.dev, project_id=self.project.id, prompt="x", session_id=legacy.id)

    def test_external_session_key_reuses_session(self):
        run1, session1 = self.start(external_session_key="ticket-1")
        run2, session2 = self.start(external_session_key="ticket-1")
        self.assertEqual(session1.id, session2.id)
        _, session3 = self.start(native_session_id="native-1")
        self.assertEqual(session3.id, session1.id)
        with self.assertRaises(AgentRunError):
            runtime_service.start_run(user=self.owner, project_id=self.project.id, prompt="x", native_session_id="native-1")


class EventAndReaperTests(AiTestMixin, TestCase):
    def _running_run(self, **kwargs):
        session = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        return AgentRun.objects.create(
            session=session, user=self.dev, project_id=self.project.id, agent_id="fake-main", provider="fake", **kwargs
        )

    def test_writer_coalesces_deltas(self):
        run = self._running_run(status="running")
        writer = RunEventWriter(run, flush_interval=3600)
        for _ in range(200):
            writer.add("delta", {"text": "x"})
        writer.add("tool_call", {"id": "1", "name": "ls", "input": {}})
        writer.flush()
        events = list(AgentRunEvent.objects.filter(run=run).order_by("seq"))
        self.assertEqual([event.type for event in events], ["delta", "tool_call"])
        self.assertEqual(events[0].payload["text"], "x" * 200)
        run.refresh_from_db()
        self.assertEqual(run.last_seq, 2)

    def test_reaper_reclaims_stale_runs(self):
        stale = self._running_run(status="running", heartbeat_at=timezone.now() - timedelta(minutes=5))
        fresh = self._running_run(status="running", heartbeat_at=timezone.now())
        old_queued = self._running_run(status="queued")
        AgentRun.objects.filter(id=old_queued.id).update(created_at=timezone.now() - timedelta(hours=1))
        reaped = reap_orphan_runs()
        self.assertCountEqual(reaped, [stale.id, old_queued.id])
        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stale.status, AgentRun.STATUS_FAILED)
        self.assertEqual(fresh.status, AgentRun.STATUS_RUNNING)
        self.assertIn(str(stale.id), self.transport.cancelled)

    def test_sse_replays_events_and_done_with_resume(self):
        run, _ = self.start()

        async def collect(after):
            return [chunk async for chunk in stream_run_events(run.id, after, poll_seconds=0.05)]

        chunks = async_to_sync(collect)(0)
        body = "".join(chunks)
        self.assertIn("event: delta", body)
        self.assertIn("event: done", body)
        self.assertTrue(body.rstrip().endswith("}"))
        resumed = "".join(async_to_sync(collect)(run.last_seq))
        self.assertNotIn("event: delta", resumed)
        self.assertIn("event: done", resumed)


class ApiTests(AiTestMixin, APITestCase):
    def _jwt(self, user):
        return f"Bearer {RefreshToken.for_user(user).access_token}"

    def test_public_api_requires_pat_and_rejects_jwt(self):
        raw_token, _ = create_personal_access_token(self.dev, "ai-test")
        url = f"/api/public/ai/agents/?project_id={self.project.id}"
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {raw_token}").status_code, 200)
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION=self._jwt(self.dev)).status_code, 401)

    def test_web_run_create_and_errors(self):
        auth = {"HTTP_AUTHORIZATION": self._jwt(self.dev)}
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/chat/runs/", {"project_id": self.project.id, "prompt": "hi", "agent_id": "fake-main"}, format="json", **auth
            )
        self.assertEqual(response.status_code, 201, response.content)
        run_id = response.json()["run"]["id"]
        self.assertEqual(AgentRun.objects.get(id=run_id).status, AgentRun.STATUS_SUCCEEDED)
        reporter = {"HTTP_AUTHORIZATION": self._jwt(self.reporter)}
        response = self.client.post("/api/chat/runs/", {"project_id": self.project.id, "prompt": "hi"}, format="json", **reporter)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "forbidden")

    def test_chat_projects_lists_agents_without_secrets(self):
        response = self.client.get("/api/chat/projects/", HTTP_AUTHORIZATION=self._jwt(self.dev))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        project = next(item for item in payload if item["id"] == self.project.id)
        self.assertEqual(project["default_agent_id"], "fake-main")
        self.assertTrue(project["agents"][0]["available"])
        self.assertNotIn("global-key", response.content.decode())

    def test_project_config_endpoint_rejects_executable(self):
        handler_raw = {"agent_overrides": {"fake-main": {"executable": "/bin/sh"}}}
        with self.assertRaises(AgentConfigError):
            normalize_project_config(self.project.id, handler_raw)

    def test_global_check_requires_platform_permission(self):
        response = self.client.post("/api/ai/agents/check/", {"agent_id": "fake-main"}, format="json", HTTP_AUTHORIZATION=self._jwt(self.dev))
        self.assertEqual(response.status_code, 403)
        response = self.client.post("/api/ai/agents/check/", {"agent_id": "fake-main"}, format="json", HTTP_AUTHORIZATION=self._jwt(self.owner))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(response.json()["version"], "fake 1.0")


class LegacyCleanupMigrationTests(TestCase):
    def test_cleanup_removes_legacy_keys_and_secrets(self):
        import importlib

        from django.apps import apps

        module = importlib.import_module("tasknexus_ai.migrations.0005_cleanup_legacy_ai_config")
        owner = User.objects.create_user(username="mig_owner", password="pwd", platform_role="OWNER")
        project = Project.objects.create(name="MigProj", description="", created_by=owner)
        record = ProjectPluginConfig.objects.create(
            project=project,
            plugin_id="ai",
            config={"model_groups": [{"title": "g"}], "mcp_servers": [], "default_agent_id": "x"},
            secrets={"model_group_api_key:g": encrypt_secret("k"), "agent_secret_env:a:K": "keep"},
        )
        module.cleanup_legacy_ai_config(apps, None)
        record.refresh_from_db()
        self.assertEqual(record.config, {"default_agent_id": "x"})
        self.assertEqual(record.secrets, {"agent_secret_env:a:K": "keep"})
