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
            "supports_dynamic_mcp": True,
            "supported_presets": {
                "execution_mode": ["read_only", "workspace_edit", "auto"],
                "reasoning_effort": ["low", "medium", "high", "max"],
            },
            "suggested_models": ["m1"],
            "credential_fields": [
                {"key": "FAKE_API_KEY", "label": "API Key", "type": "secret"},
                {"key": "FAKE_BASE_URL", "label": "API Base URL", "type": "url"},
            ],
            "secret_env_keys": ["FAKE_API_KEY"],
            "option_fields": [
                {
                    "key": "mode",
                    "type": "select",
                    "scope": "runtime",
                    "choices": [{"value": "safe"}, {"value": "edit"}, {"value": "yolo"}],
                    "default": "safe",
                    "dangerous_values": ["yolo"],
                },
                {
                    "key": "effort",
                    "type": "select",
                    "scope": "runtime",
                    "choices": [{"value": "default"}, {"value": "low"}, {"value": "medium"}, {"value": "high"}, {"value": "max"}],
                    "default": "default",
                },
                {
                    "key": "channel_route",
                    "type": "select",
                    "scope": "agent",
                    "choices": [{"value": "default"}, {"value": "direct"}],
                    "default": "default",
                },
            ],
        }

    def resolve_presets(self, presets):
        resolved = {}
        mode = str(presets.get("execution_mode") or "")
        if mode == "read_only":
            resolved["mode"] = "safe"
        elif mode == "workspace_edit":
            resolved["mode"] = "edit"
        elif mode == "auto":
            resolved["mode"] = "yolo"
        effort = str(presets.get("reasoning_effort") or "")
        if effort in ("low", "medium", "high", "max"):
            resolved["effort"] = effort
        return resolved

    def create_parse_state(self):
        return {}

    def get_relay_spec(self, env):
        return {
            "protocol": "openai",
            "upstream_base_url": str(env.get("FAKE_BASE_URL") or "https://fake.upstream.example"),
            "upstream_headers": {"Authorization": f"Bearer {env['FAKE_API_KEY']}"} if env.get("FAKE_API_KEY") else {},
            "base_url_env_key": "FAKE_BASE_URL",
            "client_key_env_key": "FAKE_API_KEY",
            "clear_env_keys": (),
            "relay_path_suffix": "",
            "strip_auth_headers": ("authorization", "x-api-key"),
            "strip_query_keys": (),
        }

    def build_command(self, request):
        self.requests.append(dict(request))
        argv = [request["executable"], "--json"]
        if request["native_session_id"]:
            argv += ["--resume", request["native_session_id"]]
        result = {"argv": argv, "stdin": request["prompt"]}
        if request.get("mcp_servers"):
            result["temp_files"] = [{"rel_path": "mcp.json", "content": "{}", "mode": "0600"}]
            result["env"] = {"FAKE_MCP_ACTIVE": "1"}
        return result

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
        for target in (
            "tasknexus_ai.services.executor.get_transport",
            "tasknexus_ai.services.runtime.get_transport",
            "tasknexus_ai.services.auth_service.get_transport",
        ):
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

    def test_project_ignores_legacy_workspace_and_knowledge_fields_and_validates_default_options(self):
        config, _ = normalize_project_config(
            self.project.id,
            {
                "agent_overrides": {
                    "fake-main": {
                        "working_dir": "/data/workspaces/999/repo",
                        "knowledge_dataset_ids": ["ds-1"],
                        "knowledge_retrieval_mode": "mcp",
                        "default_options": {"mode": "edit"},
                    }
                }
            },
        )
        self.assertEqual(config["agent_overrides"]["fake-main"], {"default_options": {"mode": "edit"}})
        with self.assertRaises(AgentConfigError):
            normalize_project_config(
                self.project.id,
                {"agent_overrides": {"fake-main": {"default_options": {"channel_route": "direct"}}}},
            )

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
        self.assertEqual(agent.home_dir, "/data/home/fake-main")

    def test_project_config_exposes_readonly_execution_fields_and_ignores_them_on_save(self):
        from .config_schema import serialize_project_config

        serialized = serialize_project_config({}, {})
        self.assertNotIn("workspace_root", serialized)
        self.assertEqual(serialized["max_timeout_seconds"], 7200)
        config, _ = normalize_project_config(self.project.id, {**serialized, "workspace_root": "/data/workspaces"})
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

    def test_global_and_project_credentials_and_atomic_bundle_isolation(self):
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
                        "env": {"FOO": "bar", "FAKE_API_KEY": "leaked-env-key"},
                        "credentials": {"FAKE_BASE_URL": "https://global.example.com"},
                        "secret_env": {"FAKE_API_KEY": "global-key"},
                    }
                ],
            }
        )
        with self.assertRaises(AgentConfigError):
            normalize_global_config(
                {"agents": [{"id": "bad", "provider": "fake", "credentials": {"FAKE_BASE_URL": "ftp://bad"}}]}
            )
        with self.assertRaises(AgentConfigError):
            normalize_project_config(
                self.project.id,
                {"agent_overrides": {"fake-main": {"credentials": {"FAKE_BASE_URL": "https://evil.example.com"}}}},
            )

        config, secrets = normalize_project_config(
            self.project.id,
            {
                "agent_overrides": {
                    "fake-main": {
                        "credentials": {"FAKE_BASE_URL": "https://proj.example.com"},
                        "secret_env": {"FAKE_API_KEY": "proj-key"},
                    }
                }
            },
        )
        ProjectPluginConfig.objects.create(project=self.project, plugin_id="ai", config=config, secrets=secrets)
        agent = resolve_project_agent(self.project.id, "fake-main")
        self.assertEqual(agent.env["FAKE_BASE_URL"], "https://proj.example.com")
        self.assertEqual(agent.env["FAKE_API_KEY"], "proj-key")
        self.assertEqual(agent.env["FOO"], "bar")
        self.assertEqual(agent.home_dir, f"/data/home/fake-main/project_{self.project.id}")

        ProjectPluginConfig.objects.filter(project=self.project, plugin_id="ai").update(
            config={"inherit_global_agents": True, "bound_agent_ids": [], "default_agent_id": "", "agent_overrides": {}},
            secrets={"agent_secret_env:fake-main:FAKE_API_KEY": encrypt_secret("proj-only-key")},
        )
        agent_key_only = resolve_project_agent(self.project.id, "fake-main")
        self.assertEqual(agent_key_only.env["FAKE_API_KEY"], "proj-only-key")
        self.assertNotIn("FAKE_BASE_URL", agent_key_only.env)
        self.assertEqual(agent_key_only.home_dir, "/data/home/fake-main")

    def test_project_save_preserves_existing_secrets_when_provider_disabled(self):
        config, secrets = normalize_project_config(
            self.project.id,
            {
                "agent_overrides": {
                    "fake-main": {
                        "credentials": {"FAKE_BASE_URL": "https://proj.example.com"},
                        "secret_env": {"FAKE_API_KEY": "proj-key"},
                    }
                }
            },
        )
        unregister_service("ai.provider.fake")
        try:
            saved_config, saved_secrets = normalize_project_config(
                self.project.id,
                {
                    "agent_overrides": {
                        "fake-main": {
                            "credentials": {"FAKE_BASE_URL": "https://proj.example.com"},
                            "secret_env": {"FAKE_API_KEY": SECRET_MASK},
                        }
                    }
                },
                existing_secrets=secrets,
                existing_config=config,
            )
            self.assertEqual(saved_secrets, secrets)
            self.assertEqual(saved_config["agent_overrides"]["fake-main"]["credentials"], {"FAKE_BASE_URL": "https://proj.example.com"})
            with self.assertRaises(AgentConfigError):
                normalize_project_config(
                    self.project.id,
                    {"agent_overrides": {"fake-main": {"secret_env": {"FAKE_API_KEY": "new-key"}}}},
                    existing_secrets=secrets,
                    existing_config=config,
                )
        finally:
            register_service("ai.provider.fake", self.provider)

    def test_resolve_model_rejects_flag_injection_even_without_allowlist(self):
        self.save_global(
            {
                "execution": {"mode": "remote_runner", "runner_url": "http://runner:8790", "runner_token": "tok"},
                "agents": [{"id": "free-model", "name": "Free", "provider": "fake", "available_models": []}],
            }
        )
        agent = resolve_project_agent(self.project.id, "free-model", include_secrets=False)
        for bad_model in ("--dangerously-skip-permissions", "-m", "ok\nbad", "ok\x00bad", "a" * 256):
            with self.assertRaises(AgentConfigError):
                agent.resolve_model(bad_model)
        self.assertEqual(agent.resolve_model("claude-sonnet-4"), "claude-sonnet-4")


class RunLifecycleTests(AiTestMixin, TestCase):
    def test_full_run_and_native_resume(self):
        run, session = self.start()
        self.assertEqual(run.status, AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(session.native_session_id, "native-1")
        self.assertEqual(session.working_dir, f"/data/workspaces/p_{self.project.id}/s_{session.id}")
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
        self.assertEqual(AgentRunEvent.objects.filter(run=run, type="error").count(), 1)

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

    def test_cancel_race_when_queued_becomes_running_notifies_runner(self):
        session = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        run = AgentRun.objects.create(
            session=session, user=self.dev, project_id=self.project.id, agent_id="fake-main", provider="fake"
        )
        original_get_run = runtime_service.get_run

        def flip_to_running_after_read(*, user, run_id):
            loaded = original_get_run(user=user, run_id=run_id)
            AgentRun.objects.filter(id=loaded.id).update(status=AgentRun.STATUS_RUNNING)
            return loaded

        with patch.object(runtime_service, "get_run", side_effect=flip_to_running_after_read):
            result = runtime_service.cancel_run(user=self.dev, run_id=run.id)
        self.assertEqual(result.status, AgentRun.STATUS_RUNNING)
        self.assertTrue(result.cancel_requested)
        self.assertEqual(self.transport.cancelled, [str(run.id)])

    def test_heartbeat_survives_transient_db_error(self):
        class FakeQuerySet:
            def update(self, **kwargs):
                return 1

            def values_list(self, *args, **kwargs):
                return self

            def first(self):
                return True

        heartbeat = executor_module._Heartbeat(999, self.transport, interval=0.01)
        original_cancel = self.transport.cancel

        def stop_on_cancel(run_id):
            result = original_cancel(run_id)
            heartbeat.stop()
            return result

        call_count = {"n": 0}

        def flaky_filter(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise RuntimeError("transient db error")
            return FakeQuerySet()

        with (
            patch.object(AgentRun.objects, "filter", side_effect=flaky_filter),
            patch.object(self.transport, "cancel", side_effect=stop_on_cancel),
            patch("tasknexus_ai.services.executor.close_old_connections") as mock_close_old,
        ):
            heartbeat.start()
            heartbeat.join(timeout=2.0)
        self.assertFalse(heartbeat.is_alive())
        self.assertEqual(self.transport.cancelled, ["999"])
        self.assertGreaterEqual(mock_close_old.call_count, 1)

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

    def test_web_run_cannot_resume_non_web_session_by_native_id(self):
        _, autotest_session = self.start(source="autotest", external_session_key="auto-key-1")
        with self.assertRaises(AgentRunError) as native_ctx:
            runtime_service.start_run(
                user=self.dev,
                project_id=self.project.id,
                prompt="hijack",
                native_session_id=autotest_session.native_session_id,
                source="web",
            )
        self.assertEqual(native_ctx.exception.status, 404)
        with self.assertRaises(AgentRunError) as external_ctx:
            runtime_service.start_run(
                user=self.dev,
                project_id=self.project.id,
                prompt="hijack",
                external_session_key="auto-key-1",
                source="web",
            )
        self.assertEqual(external_ctx.exception.status, 404)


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
        self.assertEqual(
            self.client.get("/api/public/ai/agents/", HTTP_AUTHORIZATION=f"Bearer {raw_token}").status_code,
            400,
        )

    def test_sessions_invalid_project_id_returns_400(self):
        raw_token, _ = create_personal_access_token(self.dev, "ai-test-bad-proj")
        self.assertEqual(
            self.client.get("/api/chat/sessions/?project_id=abc", HTTP_AUTHORIZATION=self._jwt(self.dev)).status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/public/ai/sessions/?project_id=abc", HTTP_AUTHORIZATION=f"Bearer {raw_token}").status_code,
            400,
        )

    def test_stream_authenticate_rejects_session_cookie_only(self):
        from django.test import RequestFactory
        from users.authentication import PersonalAccessTokenAuthentication

        from .stream_views import _authenticate

        django_request = RequestFactory().get("/api/stream/public/ai/runs/1/events/")
        django_request.user = self.dev
        self.assertIsNone(_authenticate(django_request, [PersonalAccessTokenAuthentication]))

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

    def test_chat_sessions_only_returns_web_sessions(self):
        web_session = ChatSession.objects.create(
            user=self.dev, project_id=self.project.id, agent_id="fake-main", source="web", title="用户会话"
        )
        legacy_web_session = ChatSession.objects.create(
            user=self.dev, project_id=self.project.id, source="web", title="旧版用户会话"
        )
        tool_sessions = {
            source: ChatSession.objects.create(
                user=self.dev, project_id=self.project.id, agent_id="fake-main", source=source, title=f"工具-{source}"
            )
            for source in ("autotest", "pipeline", "service", "api", "client_agent")
        }
        ChatMessage.objects.create(session=web_session, role="user", content="你好")
        for session in tool_sessions.values():
            ChatMessage.objects.create(session=session, role="user", content="工具提示词")

        auth = {"HTTP_AUTHORIZATION": self._jwt(self.dev)}
        list_response = self.client.get("/api/chat/sessions/", **auth)
        self.assertEqual(list_response.status_code, 200)
        returned_ids = {item["id"] for item in list_response.json()}
        self.assertEqual(returned_ids, {web_session.id, legacy_web_session.id})

        self.assertEqual(self.client.get(f"/api/chat/{web_session.id}/messages/", **auth).status_code, 200)
        for session in tool_sessions.values():
            self.assertEqual(self.client.get(f"/api/chat/{session.id}/messages/", **auth).status_code, 404)
            self.assertEqual(
                self.client.patch(f"/api/chat/{session.id}/session/", {"title": "改名"}, format="json", **auth).status_code,
                404,
            )
            self.assertEqual(self.client.delete(f"/api/chat/{session.id}/session/", **auth).status_code, 404)
            run_response = self.client.post(
                "/api/chat/runs/",
                {"project_id": self.project.id, "prompt": "hi", "session_id": session.id},
                format="json",
                **auth,
            )
            self.assertEqual(run_response.status_code, 404)
            self.assertEqual(run_response.json()["code"], "not_found")
            session.refresh_from_db()
            self.assertEqual(session.messages.count(), 1)

        raw_token, _ = create_personal_access_token(self.dev, "ai-pat-sessions")
        pat_auth = {"HTTP_AUTHORIZATION": f"Bearer {raw_token}"}
        public_list = self.client.get("/api/public/ai/sessions/", **pat_auth)
        self.assertEqual(public_list.status_code, 200)
        public_ids = {item["id"] for item in public_list.json()}
        self.assertIn(tool_sessions["autotest"].id, public_ids)
        self.assertIn(tool_sessions["api"].id, public_ids)
        self.assertEqual(self.client.get(f"/api/public/ai/sessions/{tool_sessions['autotest'].id}/", **pat_auth).status_code, 200)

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


class DynamicMcpAndPipelineComponentTests(AiTestMixin, TestCase):
    def test_validate_mcp_servers_rejects_ssrf_and_invalid_entries(self):
        from .config_schema import validate_mcp_servers

        for bad in (
            [{"name": "bad name", "url": "http://backend:8000/mcp"}],
            [{"name": "gat", "transport": "stdio", "url": "http://backend:8000/mcp"}],
            [{"name": "gat", "url": "http://169.254.169.254/latest/meta-data"}],
            [{"name": "gat", "url": "http://backend:8000/mcp", "headers": {"X-Bad": "a\nb"}}],
        ):
            with self.assertRaises(AgentConfigError):
                validate_mcp_servers(bad)
        cleaned = validate_mcp_servers(
            [{"name": "gat", "url": "http://backend:8000/api/autotest/devices/1/mcp/", "headers": {"Authorization": "Bearer x"}}]
        )
        self.assertEqual(cleaned[0]["transport"], "http")

    def test_dynamic_mcp_run_passes_temp_files_env_and_clears_encrypted_secrets(self):
        with self.assertRaises(AgentRunError) as ctx:
            runtime_service.start_run(
                user=self.dev,
                project_id=self.project.id,
                prompt="hi",
                source="api",
                mcp_servers=[{"name": "gat", "url": "http://backend:8000/mcp"}],
            )
        self.assertEqual(ctx.exception.status, 403)

        run, _ = self.start(
            source="autotest",
            quota_pool="automation",
            trusted_internal=True,
            mcp_servers=[
                {
                    "name": "gat",
                    "transport": "http",
                    "url": "http://backend:8000/api/autotest/devices/7/mcp/",
                    "headers": {"Authorization": "Bearer lease-tok"},
                }
            ],
            caller_meta={"autotest_device_id": 7},
        )
        self.assertEqual(run.status, AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(run.runtime_secrets_encrypted, "")
        self.assertEqual(self.transport.calls[0]["temp_files"][0]["rel_path"], "mcp.json")
        self.assertEqual(self.transport.calls[0]["env"]["FAKE_MCP_ACTIVE"], "1")
        self.assertEqual(self.provider.requests[0]["mcp_servers"][0]["name"], "gat")

    def test_automation_source_bypasses_per_user_concurrency_limit(self):
        for idx in range(2):
            session = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
            AgentRun.objects.create(
                session=session,
                user=self.dev,
                project_id=self.project.id,
                agent_id="fake-main",
                provider="fake",
                source="web",
                quota_pool="user",
                status=AgentRun.STATUS_RUNNING,
            )
        with self.assertRaises(AgentRunError) as web_ctx:
            runtime_service.start_run(user=self.dev, project_id=self.project.id, prompt="web-blocked", source="web")
        self.assertEqual(web_ctx.exception.status, 429)

        run, _ = self.start(prompt="auto-allowed", source="custom_worker", quota_pool="automation", trusted_internal=True)
        self.assertEqual(run.status, AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(run.quota_pool, "automation")
        self.assertEqual(run.source, "custom_worker")

    def test_ai_agent_run_component_mounts_mcp_and_cleans_up_resources(self):
        from pipeline.core.data.base import DataObject
        from tasks.models import TaskInstance
        from users.models import PersonalAccessToken
        from workflows.models import WorkflowDefinition

        from .components.collections.ai_agent import AiAgentRunService

        workflow = WorkflowDefinition.objects.create(
            project=self.project,
            name="AI Flow",
            created_by=self.dev,
            graph_data={"nodes": [], "edges": []},
        )
        task = TaskInstance.objects.create(
            name="AI Task",
            workflow=workflow,
            pipeline_id="pipe-ai-1",
            created_by=self.dev,
            status="RUNNING",
        )
        revoked_leases: list[str] = []

        class FakeDeviceMcpService:
            def issue_lease(self, user, device_id, **kwargs):
                return {
                    "lease_id": "lease-42",
                    "token": "signed-lease-42",
                    "device_id": device_id,
                    "mcp_url": f"http://backend:8000/api/autotest/devices/{device_id}/mcp/",
                }

            def revoke_lease(self, lease_id):
                revoked_leases.append(lease_id)

        register_service("autotest.device_mcp", FakeDeviceMcpService())
        register_service(
            "ai.run_cleanup.autotest",
            lambda payload: revoked_leases.append(str(payload.get("lease_id") or "")),
        )
        self.addCleanup(unregister_service, "autotest.device_mcp")
        self.addCleanup(unregister_service, "ai.run_cleanup.autotest")

        service = AiAgentRunService()
        service.root_pipeline_id = task.pipeline_id
        service.id = "node-ai-1"
        data = DataObject(
            inputs={
                "agent_id": "fake-main",
                "prompt": "打开首页并检查登录状态",
                "execution_mode": "read_only",
                "reasoning_effort": "high",
                "options": {"effort": "max"},
                "enable_platform_mcp": True,
                "autotest_device_id": "42",
                "fail_on_error": True,
            },
            outputs={},
        )
        parent_data = DataObject(inputs={}, outputs={})
        with self.captureOnCommitCallbacks(execute=True):
            executed = service.execute(data, parent_data)
        self.assertTrue(executed, getattr(data.outputs, "ex_data", ""))
        self.assertEqual(len(self.provider.requests[0]["mcp_servers"]), 2)
        self.assertNotIn("X-TaskNexus-MCP-Tools", self.provider.requests[0]["mcp_servers"][0]["headers"])
        self.assertEqual(self.provider.requests[0]["options"], {"mode": "safe", "effort": "max"})
        self.assertTrue(service.schedule(data, parent_data))
        self.assertEqual(data.get_one_of_outputs("status"), AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(data.get_one_of_outputs("content"), "Hello")
        self.assertEqual(data.get_one_of_outputs("native_session_id"), "native-1")
        self.assertIn("lease-42", revoked_leases)
        self.assertFalse(PersonalAccessToken.objects.filter(name=f"tn-platform-mcp:task:{task.id}").exists())

    def test_pipeline_component_passes_platform_mcp_tools_header(self):
        from pipeline.core.data.base import DataObject
        from tasks.models import TaskInstance
        from workflows.models import WorkflowDefinition

        from .components.collections.ai_agent import AiAgentRunService

        workflow = WorkflowDefinition.objects.create(
            project=self.project,
            name="AI Scoped MCP Flow",
            created_by=self.dev,
            graph_data={"nodes": [], "edges": []},
        )
        task = TaskInstance.objects.create(
            name="AI Scoped MCP Task",
            workflow=workflow,
            pipeline_id="pipe-ai-scoped-1",
            created_by=self.dev,
            status="RUNNING",
        )
        service = AiAgentRunService()
        service.root_pipeline_id = task.pipeline_id
        service.id = "node-ai-scoped"
        data = DataObject(
            inputs={
                "agent_id": "fake-main",
                "prompt": "仅查看性能报告",
                "enable_platform_mcp": True,
                "platform_mcp_tools": "autotest_perf_*",
            },
            outputs={},
        )
        parent_data = DataObject(inputs={}, outputs={})
        with self.captureOnCommitCallbacks(execute=True):
            executed = service.execute(data, parent_data)
        self.assertTrue(executed, getattr(data.outputs, "ex_data", ""))
        platform_server = self.provider.requests[0]["mcp_servers"][0]
        self.assertEqual(platform_server["name"], "tasknexus")
        self.assertEqual(platform_server["headers"]["X-TaskNexus-MCP-Tools"], "autotest_perf_*")

    def test_on_task_terminal_revoked_cancels_active_pipeline_runs(self):
        from types import SimpleNamespace

        from .plugin import AiPlugin

        session = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main", source="pipeline")
        run = AgentRun.objects.create(
            session=session,
            user=self.dev,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            source="pipeline",
            status=AgentRun.STATUS_RUNNING,
            caller_meta={"pipeline_id": "pipe-revoke-1"},
        )
        AiPlugin().on_task_terminal(SimpleNamespace(pipeline_id="pipe-revoke-1"), "REVOKED")
        run.refresh_from_db()
        self.assertTrue(run.cancel_requested)
        self.assertEqual(self.transport.cancelled, [str(run.id)])


class AgentModelsDiscoveryTests(AiTestMixin, APITestCase):
    def _auth_headers(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_non_overridable_provider_clears_models_and_returns_unsupported(self):
        class FixedModelProvider(FakeProvider):
            def get_metadata(self):
                metadata = super().get_metadata()
                metadata["provider"] = "fixed"
                metadata["supports_model_override"] = False
                metadata["suggested_models"] = ["ignored-static-model"]
                return metadata

        register_service("ai.provider.fixed", FixedModelProvider())
        self.addCleanup(unregister_service, "ai.provider.fixed")

        config, _ = self.save_global({
            "execution": {"mode": "remote_runner", "runner_url": "http://runner:8790", "runner_token": "tok"},
            "agents": [
                {
                    "id": "fixed-agent",
                    "name": "Fixed",
                    "provider": "fixed",
                    "default_model": "should-be-cleared",
                    "available_models": ["should-also-clear"],
                }
            ],
        })
        self.assertEqual(config["agents"][0]["default_model"], "")
        self.assertEqual(config["agents"][0]["available_models"], [])

        response = self.client.post(
            "/api/ai/agents/models/",
            {"agent_id": "fixed-agent"},
            format="json",
            **self._auth_headers(self.owner),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"models": [], "source": "unsupported", "error": ""})

    def test_models_from_provider_api_with_saved_and_draft_credentials(self):
        captured = {}

        def list_models(context):
            captured.update(context)
            return ["dyn-a", "dyn-b", "dyn-a"]

        self.provider.list_models = list_models
        response = self.client.post(
            "/api/ai/agents/models/",
            {
                "agent_id": "fake-main",
                "credentials": {"FAKE_BASE_URL": "https://draft.example.com"},
                "secret_env": {"FAKE_API_KEY": SECRET_MASK},
            },
            format="json",
            **self._auth_headers(self.owner),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"models": ["dyn-a", "dyn-b"], "source": "api", "error": ""})
        self.assertEqual(captured["env"]["FAKE_API_KEY"], "global-key")
        self.assertEqual(captured["env"]["FAKE_BASE_URL"], "https://draft.example.com")

    def test_models_from_provider_cli_via_runner_check(self):
        self.provider.build_list_models_command = lambda executable: [executable, "--list-models"]
        self.provider.parse_models_output = lambda stdout, stderr="": [
            line.strip() for line in stdout.splitlines() if line.strip()
        ]
        self.transport.check = lambda **kwargs: {
            "ok": True,
            "return_code": 0,
            "stdout": "cli-model-1\ncli-model-2\n",
            "stderr": "",
            "error": "",
        }
        response = self.client.post(
            "/api/ai/agents/models/",
            {"agent_id": "fake-main", "project_id": self.project.id},
            format="json",
            **self._auth_headers(self.reporter),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"models": ["cli-model-1", "cli-model-2"], "source": "cli", "error": ""})

    def test_models_failure_never_falls_back_to_suggested_models(self):
        def failing_list_models(context):
            raise RuntimeError("连接超时")

        self.provider.list_models = failing_list_models
        response = self.client.post(
            "/api/ai/agents/models/",
            {"agent_id": "fake-main"},
            format="json",
            **self._auth_headers(self.owner),
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["models"], [])
        self.assertEqual(payload["source"], "none")
        self.assertIn("连接超时", payload["error"])

    def test_global_models_probe_requires_plugin_manage_permission(self):
        response = self.client.post(
            "/api/ai/agents/models/",
            {"agent_id": "fake-main"},
            format="json",
            **self._auth_headers(self.reporter),
        )
        self.assertEqual(response.status_code, 403)

    def test_runtime_snapshot_and_cancel_by_id(self):
        from .events import RunEventWriter
        from .models import AgentRun, ChatMessage, ChatSession
        from .services.runtime import runtime_service

        session = ChatSession.objects.create(
            user=self.owner,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            model="fake-1",
            source="autotest",
        )
        assistant_msg = ChatMessage.objects.create(
            session=session,
            role="assistant",
            content="测试完成",
            metadata={"tool_calls": [{"name": "device_screenshot", "input": {}, "output": "ok", "is_error": False}]},
        )
        run = AgentRun.objects.create(
            session=session,
            user=self.owner,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            model="fake-1",
            source="autotest",
            status=AgentRun.STATUS_QUEUED,
            assistant_message=assistant_msg,
            usage={"input_tokens": 100, "output_tokens": 50},
        )
        writer = RunEventWriter(run)
        writer.add("thought", {"text": "检查登录界面"})
        writer.add("tool_call", {"id": "c1", "name": "device_screenshot", "input": {}})
        writer.flush()

        snapshot_all = runtime_service.get_run_snapshot(run_id=run.id, after_seq=0)
        self.assertIsNotNone(snapshot_all)
        self.assertEqual(len(snapshot_all["events"]), 2)
        self.assertEqual(snapshot_all["assistant_content"], "测试完成")
        self.assertEqual(len(snapshot_all["assistant_metadata"]["tool_calls"]), 1)

        snapshot_delta = runtime_service.get_run_snapshot(run_id=run.id, after_seq=1)
        self.assertEqual(len(snapshot_delta["events"]), 1)
        self.assertEqual(snapshot_delta["events"][0]["type"], "tool_call")

        self.assertTrue(runtime_service.cancel_run_by_id(run_id=run.id))
        run.refresh_from_db()
        self.assertEqual(run.status, AgentRun.STATUS_CANCELLED)
        self.assertFalse(runtime_service.cancel_run_by_id(run_id=run.id))
        self.assertIsNone(runtime_service.get_run_snapshot(run_id=999999))


class MultiRunnerAndVpnTests(AiTestMixin, APITestCase):
    def _auth_headers(self, user: User) -> dict[str, str]:
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_runner_key_validation_and_reference_protection(self):
        with self.assertRaises(AgentConfigError):
            normalize_global_config(
                {
                    "execution": {
                        "runner_url": "http://ai-agent-runner:8790",
                        "runners": {"default": {"label": "x", "url": "http://vpn:8790"}},
                    },
                    "agents": [],
                }
            )
        with self.assertRaises(AgentConfigError):
            normalize_global_config(
                {
                    "execution": {
                        "runner_url": "http://ai-agent-runner:8790",
                        "runners": {"a" * 26: {"label": "too-long", "url": "http://vpn:8790"}},
                    },
                    "agents": [],
                }
            )
        with self.assertRaises(AgentConfigError):
            normalize_global_config(
                {
                    "execution": {"runner_url": "http://ai-agent-runner:8790", "runners": {}},
                    "agents": [{"id": "fake-vpn", "provider": "fake", "runner": "vpn"}],
                }
            )

    def test_vpn_runner_precheck_execution_target_and_cancel_target(self):
        self.save_global(
            {
                "execution": {
                    "mode": "remote_runner",
                    "runner_url": "http://ai-agent-runner:8790",
                    "runner_token": "tok",
                    "runners": {
                        "vpn": {"label": "VPN 出口", "url": "http://ai-agent-runner-vpn:8790", "vpn": True},
                    },
                },
                "agents": [
                    {
                        "id": "fake-vpn",
                        "name": "Fake VPN",
                        "provider": "fake",
                        "runner": "vpn",
                        "default_model": "m1",
                        "available_models": ["m1"],
                    }
                ],
            }
        )

        class FakeVpnService:
            def __init__(self, ready: bool):
                self.ready = ready

            def is_ready(self):
                return self.ready

            def status(self):
                return {
                    "enabled": True,
                    "ready": self.ready,
                    "node": "HK 01" if self.ready else "",
                    "delay_ms": 50 if self.ready else None,
                    "error": "" if self.ready else "网关未就绪",
                }

            def proxy_url(self):
                return "http://services:pwd@vpn-gateway:7890" if self.ready else None

        register_service("vpn.egress", FakeVpnService(False))
        self.addCleanup(unregister_service, "vpn.egress")
        with self.assertRaises(AgentRunError) as ctx:
            self.start(agent_id="fake-vpn")
        self.assertEqual(ctx.exception.code, "vpn_unavailable")
        self.assertEqual(ctx.exception.status, 503)

        register_service("vpn.egress", FakeVpnService(True))
        captured_targets: list[str] = []

        def fake_get_transport(execution, target="runner"):
            captured_targets.append(target)
            return self.transport

        with patch("tasknexus_ai.services.executor.get_transport", side_effect=fake_get_transport):
            run, _ = self.start(agent_id="fake-vpn")
        self.assertEqual(run.execution_target, "runner:vpn")
        self.assertEqual(captured_targets, ["runner:vpn"])

        # 运行结束后即使 Agent 改回默认 Runner，取消仍按 run.execution_target 路由
        self.save_global(
            {
                "execution": {
                    "mode": "remote_runner",
                    "runner_url": "http://ai-agent-runner:8790",
                    "runner_token": "tok",
                    "runners": {
                        "vpn": {"label": "VPN 出口", "url": "http://ai-agent-runner-vpn:8790", "vpn": True},
                    },
                },
                "agents": [{"id": "fake-vpn", "name": "Fake VPN", "provider": "fake", "runner": ""}],
            }
        )
        cancel_targets: list[str] = []

        def cancel_get_transport(execution, target="runner"):
            cancel_targets.append(target)
            return self.transport

        with patch("tasknexus_ai.services.runtime.get_transport", side_effect=cancel_get_transport):
            from .services.runtime import _cancel_on_runner

            _cancel_on_runner(run.id)
        self.assertEqual(cancel_targets, ["runner:vpn"])

    def test_check_agent_and_list_models_with_vpn_proxy_and_unsaved_runner(self):
        self.save_global(
            {
                "execution": {
                    "mode": "remote_runner",
                    "runner_url": "http://ai-agent-runner:8790",
                    "runner_token": "tok",
                    "runners": {
                        "vpn": {"label": "VPN 出口", "url": "http://ai-agent-runner-vpn:8790", "vpn": True},
                    },
                },
                "agents": [
                    {
                        "id": "fake-vpn",
                        "name": "Fake VPN",
                        "provider": "fake",
                        "runner": "vpn",
                    }
                ],
            }
        )

        class ReadyVpn:
            def is_ready(self):
                return True

            def status(self):
                return {"enabled": True, "ready": True, "node": "HK-Secret-01", "delay_ms": 45, "error": ""}

            def proxy_url(self):
                return "http://services:pwd@vpn-gateway:7890"

        register_service("vpn.egress", ReadyVpn())
        self.addCleanup(unregister_service, "vpn.egress")

        owner_check = self.client.post(
            "/api/ai/agents/check/",
            {"agent_id": "fake-vpn"},
            format="json",
            **self._auth_headers(self.owner),
        )
        self.assertEqual(owner_check.status_code, 200)
        self.assertEqual(owner_check.json()["runner"]["key"], "vpn")
        self.assertEqual(owner_check.json()["vpn"]["node"], "HK-Secret-01")

        dev_check = self.client.post(
            "/api/ai/agents/check/",
            {"agent_id": "fake-vpn", "project_id": self.project.id},
            format="json",
            **self._auth_headers(self.dev),
        )
        self.assertEqual(dev_check.status_code, 200)
        self.assertTrue(dev_check.json()["vpn"]["ready"])
        self.assertNotIn("node", dev_check.json()["vpn"])

        received_proxy: list[str] = []

        def fake_list_models(context):
            received_proxy.append(str(context.get("proxy_url") or ""))
            return ["model-via-vpn"]

        self.provider.list_models = fake_list_models
        models_resp = self.client.post(
            "/api/ai/agents/models/",
            {"provider": "fake", "runner": "vpn"},
            format="json",
            **self._auth_headers(self.owner),
        )
        self.assertEqual(models_resp.status_code, 200)
        self.assertEqual(models_resp.json()["models"], ["model-via-vpn"])
        self.assertEqual(received_proxy, ["http://services:pwd@vpn-gateway:7890"])


class RelayCallerControlAndDecouplingTests(AiTestMixin, APITestCase):
    def _pat_headers(self, user):
        raw, _ = create_personal_access_token(user, "relay-test-pat")
        return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}

    def _jwt_headers(self, user):
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def test_runtime_option_precedence_and_agent_scope_protection(self):
        self.save_global(
            {
                "execution": {"mode": "remote_runner", "runner_url": "http://runner:8790", "runner_token": "tok"},
                "agents": [
                    {
                        "id": "fake-main",
                        "name": "Fake",
                        "provider": "fake",
                        "options": {"mode": "safe", "effort": "low", "channel_route": "direct"},
                    }
                ],
            }
        )
        ProjectPluginConfig.objects.create(
            project=self.project,
            plugin_id="ai",
            config={"agent_overrides": {"fake-main": {"default_options": {"effort": "medium"}}}},
            secrets={},
        )

        agents_resp = self.client.get(
            f"/api/ai/agents/?project_id={self.project.id}",
            **self._jwt_headers(self.dev),
        )
        self.assertEqual(agents_resp.status_code, 200)
        public_agent = agents_resp.json()[0]
        self.assertEqual([field["key"] for field in public_agent["runtime_option_fields"]], ["mode", "effort"])
        self.assertEqual(public_agent["default_options"], {"mode": "safe", "effort": "medium"})
        self.assertEqual(
            public_agent["supported_presets"],
            {"execution_mode": ["read_only", "workspace_edit", "auto"], "reasoning_effort": ["low", "medium", "high", "max"]},
        )

        run, _ = self.start(
            execution_mode="auto",
            reasoning_effort="high",
            options={"effort": "max"},
        )
        self.assertEqual(run.options, {"mode": "yolo", "effort": "max"})
        self.assertEqual(
            self.provider.requests[-1]["options"],
            {"mode": "yolo", "effort": "max", "channel_route": "direct"},
        )

        with self.assertRaises(AgentRunError) as scope_err:
            runtime_service.start_run(
                user=self.dev,
                project_id=self.project.id,
                prompt="hi",
                options={"channel_route": "default"},
            )
        self.assertEqual(scope_err.exception.status, 400)

    def test_public_runs_and_invoke_support_caller_runtime_options_and_timeout(self):
        pat_headers = self._pat_headers(self.dev)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/public/ai/runs/",
                {
                    "project_id": self.project.id,
                    "agent_id": "fake-main",
                    "prompt": "review code",
                    "execution_mode": "read_only",
                    "reasoning_effort": "high",
                    "timeout_seconds": 120,
                },
                format="json",
                **pat_headers,
            )
        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["run"]["options"], {"mode": "safe", "effort": "high"})
        self.assertEqual(payload["run"]["quota_pool"], "user")
        self.assertNotIn("working_dir", payload["session"])
        self.assertEqual(self.transport.calls[-1]["timeout_seconds"], 120)

    def test_context_provider_and_cleanup_hooks_decouple_relay(self):
        cleaned: list[dict] = []

        class FakeContextProvider:
            def list_project_resources(self, user, project_id):
                return [{"id": "ctx-1", "name": "Demo Context"}]

            def prepare_run(self, *, user, project_id, prompt, agent_meta, config, timeout_seconds):
                return {
                    "prompt_prefix": "上下文片段",
                    "citations": [{"document_name": "doc.md", "score": 0.9}],
                    "mcp_servers": [{"name": "ctx-mcp", "transport": "http", "url": "http://backend:8000/ctx-mcp"}],
                    "cleanup_handlers": [{"handler": "fake_ctx", "payload": {"token": "t-1"}}],
                    "meta": {"ctx_tag": "attached"},
                }

        register_service("ai.context_provider.fake_ctx", FakeContextProvider())
        register_service("ai.run_cleanup.fake_ctx", lambda payload: cleaned.append(payload))
        self.addCleanup(unregister_service, "ai.context_provider.fake_ctx")
        self.addCleanup(unregister_service, "ai.run_cleanup.fake_ctx")

        projects_resp = self.client.get("/api/chat/projects/", **self._jwt_headers(self.dev))
        self.assertEqual(projects_resp.status_code, 200)
        proj = next(item for item in projects_resp.json() if item["id"] == self.project.id)
        self.assertTrue(proj["context_providers"]["fake_ctx"]["available"])
        self.assertEqual(proj["context_providers"]["fake_ctx"]["resources"][0]["id"], "ctx-1")

        run, session = self.start(
            context_attachments={"fake_ctx": {"enabled": True}},
        )
        self.assertEqual(run.status, AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(cleaned, [{"token": "t-1"}])
        self.assertTrue(self.transport.calls[-1]["stdin"].startswith("上下文片段\n\n"))
        self.assertEqual(self.provider.requests[-1]["mcp_servers"][0]["name"], "ctx-mcp")
        reply = ChatMessage.objects.get(id=run.assistant_message_id)
        self.assertEqual(reply.metadata["citations"][0]["document_name"], "doc.md")
        self.assertEqual(session.context_attachments, {"fake_ctx": {"enabled": True}})
        from .serializers import serialize_run

        serialized_run = serialize_run(run)
        self.assertEqual(serialized_run["caller_meta"], {"ctx_tag": "attached"})
        self.assertNotIn("_cleanup_handlers", serialized_run["caller_meta"])
        self.assertNotIn("_prompt_prefix", serialized_run["caller_meta"])
        self.assertNotIn("_citations", serialized_run["caller_meta"])

    def test_runner_health_and_browser_auth_lifecycle(self):
        class OAuthFakeProvider(FakeProvider):
            def get_metadata(self):
                meta = super().get_metadata()
                meta["provider"] = "oauth_fake"
                meta["auth"] = {
                    "modes": ["browser_oauth", "api_key"],
                    "default_mode": "browser_oauth",
                    "browser_login": {
                        "supported": True,
                        "flow": "browser_code",
                        "label": "OAuth 浏览器登录",
                        "supports_status": True,
                        "supports_logout": True,
                    },
                }
                return meta

            def build_auth_login_command(self, executable, login_options=None):
                return {"argv": [executable, "login", "--no-browser"], "use_pty": True, "flow": "browser_code"}

            def parse_auth_output(self, output):
                return {
                    "auth_url": "https://accounts.example.com/oauth?id=1",
                    "needs_input": "Enter code:" in output,
                    "input_prompt": "请输入授权码",
                }

            def build_auth_status_command(self, executable):
                return [executable, "login", "--status"]

            def parse_auth_status(self, return_code, stdout, stderr):
                return {
                    "logged_in": return_code == 0,
                    "auth_method": "browser_oauth" if return_code == 0 else "none",
                    "account": "alice@example.com" if return_code == 0 else "",
                    "detail": stdout.strip(),
                }

            def build_auth_logout_command(self, executable):
                return [executable, "logout"]

        oauth_provider = OAuthFakeProvider()
        register_service("ai.provider.oauth_fake", oauth_provider)
        self.addCleanup(unregister_service, "ai.provider.oauth_fake")

        self.save_global(
            {
                "execution": {
                    "mode": "remote_runner",
                    "runner_url": "http://runner:8790",
                    "runner_token": "tok",
                    "runners": {
                        "vpn": {"label": "VPN 出口", "url": "http://runner-vpn:8790", "vpn": True},
                    },
                },
                "agents": [
                    {
                        "id": "oauth-agent",
                        "name": "OAuth Agent",
                        "provider": "oauth_fake",
                        "runner": "vpn",
                    }
                ],
            }
        )

        providers_resp = self.client.get("/api/ai/providers/", **self._jwt_headers(self.owner))
        self.assertEqual(providers_resp.status_code, 200)
        oauth_meta = next(item for item in providers_resp.json() if item["provider"] == "oauth_fake")
        self.assertTrue(oauth_meta["auth"]["browser_login"]["supported"])
        self.assertEqual(oauth_meta["auth"]["browser_login"]["flow"], "browser_code")

        forbidden_resp = self.client.post("/api/ai/runners/health/", {"runner": ""}, format="json", **self._jwt_headers(self.dev))
        self.assertEqual(forbidden_resp.status_code, 403)

        class AuthFakeTransport(FakeTransport):
            def __init__(self):
                super().__init__()
                self.session_output = "Open https://accounts.example.com/oauth?id=1\nEnter code: "
                self.session_status = "running"
                self.received_inputs = []
                self.cancelled_sessions = []

            def health(self):
                return {"status": "ok", "version": "2.0.0", "active_runs": 1, "max_concurrency": 4}

            def start_auth_session(self, **kwargs):
                return {"session_id": kwargs["session_id"], "status": "running", "pid": 42}

            def poll_auth_session(self, session_id, *, offset=0):
                chunk = self.session_output[offset:]
                return {
                    "session_id": session_id,
                    "status": self.session_status,
                    "output_chunk": chunk,
                    "next_offset": len(self.session_output),
                    "return_code": 0 if self.session_status == "succeeded" else None,
                    "error": "",
                }

            def send_auth_input(self, session_id, *, data):
                self.received_inputs.append(data)
                self.session_output += "\nSigned in!\n"
                self.session_status = "succeeded"
                return {"ok": True}

            def cancel_auth_session(self, session_id):
                self.cancelled_sessions.append(session_id)
                return True

        auth_transport = AuthFakeTransport()
        with patch("tasknexus_ai.services.auth_service.get_transport", return_value=auth_transport):
            health_resp = self.client.post("/api/ai/runners/health/", {"runner": ""}, format="json", **self._jwt_headers(self.owner))
            self.assertEqual(health_resp.status_code, 200)
            self.assertTrue(health_resp.json()["ok"])
            self.assertEqual(health_resp.json()["active_runs"], 1)

            status_resp = self.client.post(
                "/api/ai/agents/auth/status/",
                {"agent_id": "oauth-agent"},
                format="json",
                **self._jwt_headers(self.owner),
            )
            self.assertEqual(status_resp.status_code, 200)
            self.assertTrue(status_resp.json()["cli_login"]["logged_in"])
            self.assertEqual(status_resp.json()["cli_login"]["account"], "alice@example.com")

            start_resp = self.client.post(
                "/api/ai/agents/auth/login/start/",
                {"agent_id": "oauth-agent"},
                format="json",
                **self._jwt_headers(self.owner),
            )
            self.assertEqual(start_resp.status_code, 200, start_resp.json())
            session_id = start_resp.json()["session_id"]

            poll1 = self.client.get(f"/api/ai/agents/auth/login/{session_id}/?offset=0", **self._jwt_headers(self.owner))
            self.assertEqual(poll1.status_code, 200)
            p1 = poll1.json()
            self.assertEqual(p1["auth_url"], "https://accounts.example.com/oauth?id=1")
            self.assertTrue(p1["needs_input"])

            inp = self.client.post(
                f"/api/ai/agents/auth/login/{session_id}/input/",
                {"data": "auth-code-999\n"},
                format="json",
                **self._jwt_headers(self.owner),
            )
            self.assertEqual(inp.status_code, 200)
            self.assertEqual(auth_transport.received_inputs, ["auth-code-999\n"])

            poll2 = self.client.get(
                f"/api/ai/agents/auth/login/{session_id}/?offset={p1['next_offset']}",
                **self._jwt_headers(self.owner),
            )
            self.assertEqual(poll2.status_code, 200)
            p2 = poll2.json()
            self.assertEqual(p2["status"], "succeeded")
            self.assertTrue(p2["auth_status"]["cli_login"]["logged_in"])

            logout_resp = self.client.post(
                "/api/ai/agents/auth/logout/",
                {"agent_id": "oauth-agent"},
                format="json",
                **self._jwt_headers(self.owner),
            )
            self.assertEqual(logout_resp.status_code, 200)
            self.assertTrue(logout_resp.json()["ok"])


class PipelineNodeSessionTests(AiTestMixin, APITestCase):
    def _jwt_headers(self, user: User) -> dict[str, str]:
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    def _create_task(self, pipeline_id: str, workspace_id: int | None = None):
        from tasks.models import TaskInstance
        from workflows.models import WorkflowDefinition

        workflow = WorkflowDefinition.objects.create(
            project=self.project,
            name="AI HITL Flow",
            created_by=self.dev,
            graph_data={"nodes": [], "edges": []},
        )
        execution_data = {"id_map": {"front-ai-1": "node-ai-hitl"}}
        if workspace_id is not None:
            execution_data["workspace_runtime"] = {
                "pipelines": {
                    pipeline_id: {
                        "workspace_id": workspace_id,
                        "workspace_name": "ws_android",
                        "agent_name": "android-1",
                        "phase": "running",
                    }
                }
            }
        return TaskInstance.objects.create(
            name="AI HITL Task",
            workflow=workflow,
            pipeline_id=pipeline_id,
            created_by=self.dev,
            status="RUNNING",
            execution_data=execution_data,
        )

    def test_always_mode_followup_commenter_mcp_reuse_and_approve(self):
        from pipeline.core.data.base import DataObject
        from projects.models import ProjectMember

        from .components.collections.ai_agent import AiAgentRunService
        from .models import AiVirtualKey, PipelineNodeSession
        from .runners import get_transport as real_get_transport
        from .services.relay_gateway import cleanup_relay_lease

        reviewer = User.objects.create_user(username="reviewer_dev", password="pw")
        ProjectMember.objects.create(project=self.project, user=reviewer, role="DEVELOPER")

        task = self._create_task("pipe-hitl-1", workspace_id=77)
        hooks_called: list[tuple] = []
        dispatched_tasks: list[dict] = []

        class FakeTaskRunner:
            def resolve_workspace_for_pipeline(self, root_task, scope_pipeline_id, root_pipeline_id):
                return {
                    "agent_id": 1,
                    "agent_name": "android-1",
                    "agent_status": "ONLINE",
                    "platform": "darwin",
                    "workspace_id": 77,
                    "workspace_name": "ws_android",
                    "resource_type": "workspace",
                }

            def dispatch_streaming_code_task(self, **kwargs):
                dispatched_tasks.append(kwargs)
                return {
                    "task_id": 900 + len(dispatched_tasks),
                    "agent_id": kwargs["agent_id"],
                    "agent_name": "android-1",
                    "workspace_id": kwargs.get("workspace_id"),
                    "workspace_name": kwargs["workspace_name"],
                    "platform": "darwin",
                }

            def iter_task_stream(self, task_id, *, timeout_seconds):
                yield {"type": "chunk", "text": '[2026-12-15T10:00:00.001] __TN_AI_EVT__ {"type":"started","pid":123}\n'}
                yield {"type": "chunk", "text": '[2026-12-15T10:00:00.010] __TN_AI_EVT__ {"type":"stdout","line":"session:ns-ws-1"}\n'}
                yield {"type": "chunk", "text": '[2026-12-15T10:00:00.020] __TN_AI_EVT__ {"type":"stdout","line":"delta:工作区分析完成"}\n'}
                yield {
                    "type": "chunk",
                    "text": '[2026-12-15T10:00:00.030] __TN_AI_EVT__ {"type":"exit","return_code":0,"timed_out":false,"cancelled":false,"stderr_tail":""}\n',
                }
                yield {"type": "eof", "status": "COMPLETED", "exit_code": 0, "error": ""}

            def cancel_task(self, task_id):
                return True

        register_service("client_agent.task_runner", FakeTaskRunner())
        register_service("ai.run_cleanup.ai_relay_lease", cleanup_relay_lease)
        self.addCleanup(unregister_service, "client_agent.task_runner")
        self.addCleanup(unregister_service, "ai.run_cleanup.ai_relay_lease")

        service = AiAgentRunService()
        service.root_pipeline_id = task.pipeline_id
        service.id = "node-ai-hitl"
        data = DataObject(
            inputs={
                "agent_id": "fake-main",
                "prompt": "请分析性能报告",
                "run_in_workspace": True,
                "enable_platform_mcp": True,
                "interactive_mode": "always",
                "human_wait_timeout_seconds": 300,
                "timeout_action": "approve_current",
            },
            outputs={},
        )
        parent_data = DataObject(inputs={}, outputs={})

        with (
            patch("tasknexus_ai.services.executor.get_transport", side_effect=real_get_transport),
            patch("tasknexus_ai.components.collections.ai_agent.get_site_url", return_value="http://wf.devops.gem.io"),
            patch("tasknexus_ai.services.executor.get_site_url", return_value="http://wf.devops.gem.io"),
            patch(
                "tasknexus_ai.components.collections.ai_agent.dispatch_task_waiting_interaction_hooks",
                side_effect=lambda *args: hooks_called.append(args),
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(service.execute(data, parent_data))

        with patch(
            "tasknexus_ai.components.collections.ai_agent.dispatch_task_waiting_interaction_hooks",
            side_effect=lambda *args: hooks_called.append(args),
        ):
            self.assertTrue(service.schedule(data, parent_data))

        session_id = data.get_one_of_outputs("session_id")
        self.assertEqual(data.get_one_of_outputs("interaction_state"), "waiting_human")
        self.assertEqual(data.get_one_of_outputs("chat_url"), f"/ai/sessions/{session_id}")
        self.assertEqual(len(hooks_called), 1)
        self.assertEqual(len(dispatched_tasks), 1)
        self.assertNotIn("sk-tn-", dispatched_tasks[0]["code_content"])
        self.assertNotIn("tnpat_", dispatched_tasks[0]["code_content"])
        self.assertNotIn("Bearer ", dispatched_tasks[0]["code_content"])
        self.assertIn("TASKNEXUS_AI_RELAY_TOKEN", dispatched_tasks[0]["environment"])

        ephemeral_keys = list(AiVirtualKey.objects.filter(project_id=self.project.id, key_type="ephemeral"))
        self.assertEqual(len(ephemeral_keys), 1)
        self.assertIsNone(ephemeral_keys[0].revoked_at)

        detail_resp = self.client.get(
            f"/api/ai/pipeline-sessions/{session_id}/",
            **self._jwt_headers(reviewer),
        )
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(detail_resp.json()["state"], "WAITING_HUMAN")
        self.assertEqual(detail_resp.json()["execution_target"], "client_agent:1:ws_android")
        self.assertTrue(detail_resp.json()["can_interact"])

        switch_resp = self.client.post(
            f"/api/ai/pipeline-sessions/{session_id}/messages/",
            {"prompt": "尝试切换", "agent_id": "another-agent"},
            format="json",
            **self._jwt_headers(reviewer),
        )
        self.assertEqual(switch_resp.status_code, 400)
        self.assertEqual(switch_resp.json()["code"], "agent_switch_forbidden")

        switch_target_resp = self.client.post(
            f"/api/ai/pipeline-sessions/{session_id}/messages/",
            {"prompt": "尝试切换执行目标", "execution_target": "runner"},
            format="json",
            **self._jwt_headers(reviewer),
        )
        self.assertEqual(switch_target_resp.status_code, 400)
        self.assertEqual(switch_target_resp.json()["code"], "execution_target_switch_forbidden")

        with (
            patch("tasknexus_ai.services.executor.get_transport", side_effect=real_get_transport),
            patch("tasknexus_ai.services.executor.get_site_url", return_value="http://wf.devops.gem.io"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            followup_resp = self.client.post(
                f"/api/ai/pipeline-sessions/{session_id}/messages/",
                {"prompt": "请补充检查内存池", "model": "m2"},
                format="json",
                **self._jwt_headers(reviewer),
            )
        self.assertEqual(followup_resp.status_code, 201, followup_resp.json())
        self.assertEqual(len(self.provider.requests), 2)
        self.assertEqual(self.provider.requests[1]["model"], "m2")
        self.assertEqual(len(self.provider.requests[1]["mcp_servers"]), 1)
        self.assertEqual(self.provider.requests[1]["mcp_servers"][0]["url"], "http://wf.devops.gem.io/mcp")
        self.assertEqual(len(dispatched_tasks), 2)

        user_messages = list(ChatMessage.objects.filter(session_id=session_id, role="user").order_by("id"))
        self.assertEqual(len(user_messages), 2)
        self.assertEqual(user_messages[1].metadata["commented_by"]["username"], "reviewer_dev")

        self.assertTrue(service.schedule(data, parent_data))
        node_session = PipelineNodeSession.objects.get(session_id=session_id)
        self.assertEqual(node_session.state, PipelineNodeSession.STATE_WAITING_HUMAN)
        self.assertEqual(node_session.turn_count, 2)

        approve_resp = self.client.post(
            f"/api/ai/pipeline-sessions/{session_id}/decide/",
            {"action": "approve", "comment": "确认按此方案执行"},
            format="json",
            **self._jwt_headers(reviewer),
        )
        self.assertEqual(approve_resp.status_code, 200)
        self.assertEqual(approve_resp.json()["state"], "APPROVED")

        self.assertTrue(service.schedule(data, parent_data))
        self.assertEqual(data.get_one_of_outputs("interaction_state"), "approved")
        self.assertEqual(data.get_one_of_outputs("decision_source"), "human")
        self.assertEqual(data.get_one_of_outputs("decision_comment"), "确认按此方案执行")
        ephemeral_keys[0].refresh_from_db()
        self.assertIsNotNone(ephemeral_keys[0].revoked_at)

    def test_on_decision_invalid_json_enters_waiting_and_timeout_auto_approves(self):
        from datetime import timedelta
        from django.utils import timezone
        from pipeline.core.data.base import DataObject

        from .components.collections.ai_agent import AiAgentRunService
        from .models import PipelineNodeSession

        task = self._create_task("pipe-hitl-timeout")
        service = AiAgentRunService()
        service.root_pipeline_id = task.pipeline_id
        service.id = "node-ai-hitl"
        data = DataObject(
            inputs={
                "agent_id": "fake-main",
                "prompt": "非 JSON 回复测试",
                "interactive_mode": "on_decision",
                "human_wait_timeout_seconds": 300,
                "timeout_action": "approve_current",
            },
            outputs={},
        )
        parent_data = DataObject(inputs={}, outputs={})

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(service.execute(data, parent_data))

        with patch("tasknexus_ai.components.collections.ai_agent.dispatch_task_waiting_interaction_hooks"):
            self.assertTrue(service.schedule(data, parent_data))

        session_id = data.get_one_of_outputs("session_id")
        node_session = PipelineNodeSession.objects.get(session_id=session_id)
        self.assertEqual(node_session.state, PipelineNodeSession.STATE_WAITING_HUMAN)
        self.assertIn("未能解析为标准 JSON", node_session.decision_summary)

        PipelineNodeSession.objects.filter(id=node_session.id).update(
            wait_deadline=timezone.now() - timedelta(seconds=5)
        )
        self.assertTrue(service.schedule(data, parent_data))
        self.assertEqual(data.get_one_of_outputs("interaction_state"), "approved")
        self.assertEqual(data.get_one_of_outputs("decision_source"), "timeout")

    def test_reject_and_task_revoked_cleanup(self):
        from types import SimpleNamespace
        from pipeline.core.data.base import DataObject

        from .components.collections.ai_agent import AiAgentRunService
        from .models import PipelineNodeSession
        from .plugin import AiPlugin

        task = self._create_task("pipe-hitl-revoke")
        revoked: list[str] = []
        register_service("ai.run_cleanup.dummy_test", lambda payload: revoked.append(str(payload.get("id"))))
        self.addCleanup(unregister_service, "ai.run_cleanup.dummy_test")

        service = AiAgentRunService()
        service.root_pipeline_id = task.pipeline_id
        service.id = "node-ai-hitl"
        data = DataObject(
            inputs={
                "agent_id": "fake-main",
                "prompt": "等待驳回",
                "interactive_mode": "always",
            },
            outputs={},
        )
        parent_data = DataObject(inputs={}, outputs={})
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(service.execute(data, parent_data))

        with patch("tasknexus_ai.components.collections.ai_agent.dispatch_task_waiting_interaction_hooks"):
            self.assertTrue(service.schedule(data, parent_data))

        session_id = data.get_one_of_outputs("session_id")
        PipelineNodeSession.objects.filter(session_id=session_id).update(
            cleanup_handlers=[{"handler": "dummy_test", "payload": {"id": "c-1"}}]
        )
        AiPlugin().on_task_terminal(SimpleNamespace(pipeline_id=task.pipeline_id), "REVOKED")
        node_session = PipelineNodeSession.objects.get(session_id=session_id)
        self.assertEqual(node_session.state, PipelineNodeSession.STATE_CANCELLED)
        self.assertEqual(revoked, ["c-1"])
