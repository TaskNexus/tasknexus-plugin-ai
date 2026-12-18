from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from django.apps import apps
from django.test import TestCase
from plugin_system.models import PluginGlobalConfig
from plugin_system.sdk.services import register_service, unregister_service
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from .config_schema import SECRET_KEEP_SENTINEL, SECRET_MASK, AiGlobalConfigHandler
from .models import AgentRun, AiMachineAccount, ChatSession
from .plugin import AiRuntimeModuleProvider
from .runners.client_agent import EVENT_FRAME_PREFIX, build_client_agent_launcher
from .services import AgentRunError, runtime_service
from .services.machine_accounts import encrypt_secret_env
from .tests import AiTestMixin


class FakeVpnEgressService:
    def __init__(self, states=None):
        self.states = dict(states or {})

    def status(self, agent_id):
        info = self.states.get(int(agent_id))
        if info is None:
            return {"enabled": False, "healthy": False, "error": "未启用 VPN"}
        return dict(info)

    def proxy_env(self, agent_id, for_task=False):
        info = self.states.get(int(agent_id)) or {}
        if not info.get("healthy"):
            return {}
        return {
            "HTTPS_PROXY": info.get("proxy", f"http://agent:vpnpwd-{agent_id}@127.0.0.1:28000"),
            "NO_PROXY": "localhost,127.0.0.1",
        }


def _jwt_headers(user):
    return {"HTTP_AUTHORIZATION": f"Bearer {RefreshToken.for_user(user).access_token}"}


class MachineAccountApiTests(AiTestMixin, APITestCase):
    def test_crud_secret_masking_and_validation(self):
        self.modules.agents[2] = {
            "id": 2,
            "name": "agent-2",
            "status": "ONLINE",
            "os": "windows",
            "arch": "x64",
            "features": ["ai"],
            "modules_state": [{"id": "ai.fake", "version": "1.0.0", "state": "installed"}],
        }
        dev_headers = _jwt_headers(self.dev)
        owner_headers = _jwt_headers(self.owner)

        self.assertEqual(self.client.get("/api/ai/machine-accounts/", **dev_headers).status_code, 403)
        self.assertEqual(self.client.get("/api/ai/machine-accounts/agents/", **dev_headers).status_code, 403)
        proj_agents = self.client.get(
            f"/api/ai/machine-accounts/agents/?project_id={self.project.id}",
            **dev_headers,
        )
        self.assertEqual(proj_agents.status_code, 200)
        self.assertEqual({item["id"] for item in proj_agents.json()}, {1, 2})

        created = self.client.post(
            "/api/ai/machine-accounts/",
            {
                "client_agent_id": 2,
                "provider_key": "fake",
                "auth_mode": "api_key",
                "credentials": {"FAKE_BASE_URL": "https://api.example.com"},
                "secret_env": {"FAKE_API_KEY": "sk-real-secret"},
                "max_concurrency": 3,
                "egress": "direct",
            },
            format="json",
            **owner_headers,
        )
        self.assertEqual(created.status_code, 201, created.content)
        account_id = created.json()["id"]
        self.assertEqual(created.json()["secret_env"], {"FAKE_API_KEY": SECRET_MASK})
        self.assertNotIn("sk-real-secret", created.content.decode())
        record = AiMachineAccount.objects.get(id=account_id)
        self.assertTrue(record.secret_env_encrypted)
        self.assertNotIn("sk-real-secret", record.secret_env_encrypted)

        duplicate = self.client.post(
            "/api/ai/machine-accounts/",
            {"client_agent_id": 2, "provider_key": "fake"},
            format="json",
            **owner_headers,
        )
        self.assertEqual(duplicate.status_code, 409)

        for bad_payload, expected_status in (
            ({"client_agent_id": 999, "provider_key": "fake"}, 404),
            ({"client_agent_id": 2, "provider_key": "fake", "egress": "proxy"}, 400),
            ({"client_agent_id": 2, "provider_key": "fake", "auth_mode": "unknown"}, 400),
            ({"client_agent_id": 2, "provider_key": "fake", "max_concurrency": 0}, 400),
            ({"client_agent_id": 2, "provider_key": "fake", "secret_env": {"UNKNOWN": "1"}}, 400),
        ):
            response = self.client.post("/api/ai/machine-accounts/", bad_payload, format="json", **owner_headers)
            self.assertEqual(response.status_code, expected_status)

        kept_mask = self.client.patch(
            f"/api/ai/machine-accounts/{account_id}/",
            {"secret_env": {"FAKE_API_KEY": SECRET_MASK}},
            format="json",
            **owner_headers,
        )
        self.assertEqual(kept_mask.status_code, 200)
        self.assertEqual(kept_mask.json()["secret_env"], {"FAKE_API_KEY": SECRET_MASK})

        kept_sentinel = self.client.patch(
            f"/api/ai/machine-accounts/{account_id}/",
            {"secret_env": {"FAKE_API_KEY": SECRET_KEEP_SENTINEL}, "max_concurrency": 5},
            format="json",
            **owner_headers,
        )
        self.assertEqual(kept_sentinel.status_code, 200)
        self.assertEqual(kept_sentinel.json()["max_concurrency"], 5)
        from .services.machine_accounts import decrypt_secret_env

        record.refresh_from_db()
        self.assertEqual(decrypt_secret_env(record), {"FAKE_API_KEY": "sk-real-secret"})

        checked = self.client.post(f"/api/ai/machine-accounts/{account_id}/check/", {}, format="json", **owner_headers)
        self.assertEqual(checked.status_code, 200)
        self.assertTrue(checked.json()["ok"])
        self.assertEqual(checked.json()["account"]["status"], AiMachineAccount.STATUS_READY)
        self.assertEqual(checked.json()["account"]["cli_version"], "fake 1.0")

        self.provider.build_list_models_command = lambda executable: [executable, "--models"]
        self.provider.parse_models_output = lambda stdout, stderr="": ["m-alpha", "m-beta"]
        models = self.client.post(f"/api/ai/machine-accounts/{account_id}/models/", {}, format="json", **owner_headers)
        self.assertEqual(models.status_code, 200)
        self.assertEqual(models.json()["models"], ["m-alpha", "m-beta"])

        cleared = self.client.patch(
            f"/api/ai/machine-accounts/{account_id}/",
            {"secret_env": {"FAKE_API_KEY": ""}},
            format="json",
            **owner_headers,
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["secret_env"], {})

        deleted = self.client.delete(f"/api/ai/machine-accounts/{account_id}/", **owner_headers)
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(AiMachineAccount.objects.filter(id=account_id).exists())


class SchedulerAndSafetyTests(AiTestMixin, TestCase):
    def _add_agent(self, agent_id, *, status="ONLINE", ready=True, egress="direct", max_concurrency=2, with_account=True):
        self.modules.agents[agent_id] = {
            "id": agent_id,
            "name": f"agent-{agent_id}",
            "status": status,
            "os": "linux",
            "arch": "x64",
            "features": ["ai"],
            "modules_state": [{"id": "ai.fake", "version": "1.0.0", "state": "installed" if ready else "failed"}],
        }
        if with_account:
            AiMachineAccount.objects.update_or_create(
                client_agent_id=agent_id,
                provider_key="fake",
                defaults={
                    "auth_mode": "api_key",
                    "secret_env_encrypted": encrypt_secret_env({"FAKE_API_KEY": f"key-{agent_id}"}),
                    "max_concurrency": max_concurrency,
                    "egress": egress,
                },
            )

    def test_empty_pool_and_full_pool(self):
        self.set_project_config(execution_agent_ids=[])
        with self.assertRaises(AgentRunError) as empty_ctx:
            self.start()
        self.assertEqual(empty_ctx.exception.status, 503)
        self.assertEqual(empty_ctx.exception.code, "no_execution_agent")

        self.set_project_config(execution_agent_ids=[1])
        self.machine_account.max_concurrency = 1
        self.machine_account.save(update_fields=["max_concurrency"])
        session = ChatSession.objects.create(user=self.owner, project_id=self.project.id, agent_id="fake-main", client_agent_id=1)
        AgentRun.objects.create(
            session=session,
            user=self.owner,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            execution_target="client_agent:1:ai-sandbox",
            status=AgentRun.STATUS_RUNNING,
        )
        with self.assertRaises(AgentRunError) as full_ctx:
            self.start()
        self.assertEqual(full_ctx.exception.status, 429)
        self.assertEqual(full_ctx.exception.code, "concurrency_limit")

    def test_least_loaded_pick_and_session_pinning(self):
        self._add_agent(2, max_concurrency=4)
        self.set_project_config(execution_agent_ids=[1, 2])
        busy_session = ChatSession.objects.create(user=self.owner, project_id=self.project.id, agent_id="fake-main", client_agent_id=1)
        AgentRun.objects.create(
            session=busy_session,
            user=self.owner,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            execution_target="client_agent:1:ai-sandbox",
            status=AgentRun.STATUS_RUNNING,
        )
        run1, session = self.start(prompt="first")
        self.assertEqual(session.client_agent_id, 2)
        self.assertEqual(run1.execution_target, "client_agent:2:ai-sandbox")

        AgentRun.objects.filter(session=busy_session).update(status=AgentRun.STATUS_SUCCEEDED)
        busy2 = ChatSession.objects.create(user=self.owner, project_id=self.project.id, agent_id="fake-main", client_agent_id=2)
        AgentRun.objects.create(
            session=busy2,
            user=self.owner,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            execution_target="client_agent:2:ai-sandbox",
            status=AgentRun.STATUS_RUNNING,
        )
        run2, _ = self.start(session_id=session.id, prompt="second")
        self.assertEqual(run2.execution_target, "client_agent:2:ai-sandbox")

        self.modules.agents[2]["status"] = "OFFLINE"
        with self.assertRaises(AgentRunError) as offline_ctx:
            self.start(session_id=session.id, prompt="third")
        self.assertEqual(offline_ctx.exception.status, 503)
        self.assertEqual(offline_ctx.exception.code, "agent_offline")

        self.modules.agents[2]["status"] = "ONLINE"
        self.modules.agents[2]["modules_state"] = [{"id": "ai.fake", "version": "1.0.0", "state": "failed"}]
        with self.assertRaises(AgentRunError) as mod_ctx:
            self.start(session_id=session.id, prompt="fourth")
        self.assertEqual(mod_ctx.exception.status, 503)
        self.assertEqual(mod_ctx.exception.code, "module_not_ready")

    def test_workspace_target_and_vpn_egress_enforcement(self):
        self._add_agent(3, egress="vpn")
        self.set_project_config(execution_agent_ids=[3])
        vpn = FakeVpnEgressService({3: {"enabled": True, "healthy": False, "error": "延迟探测失败"}})
        register_service("vpn.egress", vpn)
        self.addCleanup(unregister_service, "vpn.egress")

        with self.assertRaises(AgentRunError) as pool_ctx:
            self.start()
        self.assertEqual(pool_ctx.exception.status, 503)
        self.assertEqual(pool_ctx.exception.code, "no_execution_agent")

        with self.assertRaises(AgentRunError) as ws_ctx:
            self.start(trusted_internal=True, execution_target="client_agent:3:my_ws")
        self.assertEqual(ws_ctx.exception.status, 503)
        self.assertEqual(ws_ctx.exception.code, "vpn_unavailable")

        vpn.states[3] = {"enabled": True, "healthy": True}
        run, session = self.start(trusted_internal=True, execution_target="client_agent:3:my_ws")
        self.assertEqual(run.execution_target, "client_agent:3:my_ws")
        self.assertEqual(session.client_agent_id, 3)
        self.assertEqual(self.transport.calls[-1]["env"]["HTTPS_PROXY"], "http://agent:vpnpwd-3@127.0.0.1:28000")

        self._add_agent(4, with_account=False)
        with self.assertRaises(AgentRunError) as acc_ctx:
            self.start(trusted_internal=True, execution_target="client_agent:4:my_ws")
        self.assertEqual(acc_ctx.exception.status, 400)
        self.assertEqual(acc_ctx.exception.code, "account_missing")

    def test_dangerous_mode_gate_and_autotest_bypass(self):
        for kwargs in (
            {"source": "web", "execution_mode": "auto"},
            {"source": "api", "execution_mode": "auto"},
            {"source": "autotest", "trusted_internal": False, "execution_mode": "auto"},
            {"source": "web", "options": {"mode": "yolo"}},
        ):
            with self.assertRaises(AgentRunError) as ctx:
                self.start(**kwargs)
            self.assertEqual(ctx.exception.status, 403)
            self.assertEqual(ctx.exception.code, "workspace_dangerous_mode_forbidden")

        auto_run, _ = self.start(source="autotest", trusted_internal=True, execution_mode="auto")
        self.assertEqual(auto_run.status, AgentRun.STATUS_SUCCEEDED)
        self.assertEqual(auto_run.options["mode"], "yolo")

        self.set_project_config(execution_agent_ids=[1], allow_workspace_dangerous_mode=True)
        web_run, _ = self.start(source="web", execution_mode="auto")
        self.assertEqual(web_run.status, AgentRun.STATUS_SUCCEEDED)


class LauncherAndProviderTests(AiTestMixin, TestCase):
    def test_launcher_seals_secrets_and_leaves_no_disk_residue(self):
        probe_script = (
            "import json, os, sys; "
            "print(json.dumps({"
            "'api_key': os.environ.get('FAKE_API_KEY'), "
            "'proxy': os.environ.get('HTTPS_PROXY'), "
            "'leaked_placeholder_env': any(k.startswith('TASKNEXUS_AI_SECRET_') for k in os.environ), "
            "'cwd': os.path.realpath(os.getcwd()), "
            "'home': os.path.realpath(os.environ.get('HOME', '')), "
            "'mcp': open(sys.argv[1], encoding='utf-8').read()"
            "}))"
        )
        mcp_json = json.dumps(
            {"mcpServers": {"tn": {"url": "https://tn.example.com/mcp", "headers": {"Authorization": "Bearer mcp-bearer-token-12345"}}}}
        )
        launcher, dispatch_env = build_client_agent_launcher(
            run_id="99",
            session_id="42",
            workspace_name="ai-sandbox",
            provider_key="fake",
            argv=[sys.executable, "-c", probe_script, "__TN_RUNTIME_DIR__/mcp.json"],
            stdin="ping",
            env={
                "FAKE_API_KEY": "super-secret-api-key",
                "HTTPS_PROXY": "http://agent:vpnpwd-secret@127.0.0.1:28000",
            },
            temp_files=[{"rel_path": "mcp.json", "content": mcp_json, "mode": "0600"}],
            timeout_seconds=30,
            cwd_mode="session_sandbox",
            home_mode="session",
        )
        for secret in ("super-secret-api-key", "vpnpwd-secret", "mcp-bearer-token-12345"):
            self.assertNotIn(secret, launcher)
        self.assertTrue(all(key.startswith("TASKNEXUS_AI_SECRET_") for key in dispatch_env))

        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as fake_cwd:
            proc_env = {**os.environ, **dispatch_env, "HOME": fake_home, "USERPROFILE": fake_home}
            completed = subprocess.run(
                [sys.executable, "-c", launcher],
                cwd=fake_cwd,
                env=proc_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            stdout_events = []
            for line in completed.stdout.splitlines():
                if line.startswith(EVENT_FRAME_PREFIX):
                    event = json.loads(line[len(EVENT_FRAME_PREFIX):])
                    if event.get("type") == "stdout":
                        stdout_events.append(json.loads(event["line"]))
            self.assertEqual(len(stdout_events), 1)
            observed = stdout_events[0]
            self.assertEqual(observed["api_key"], "super-secret-api-key")
            self.assertEqual(observed["proxy"], "http://agent:vpnpwd-secret@127.0.0.1:28000")
            self.assertFalse(observed["leaked_placeholder_env"])
            self.assertEqual(observed["cwd"], os.path.realpath(os.path.join(fake_cwd, "s_42")))
            self.assertIn("mcp-bearer-token-12345", observed["mcp"])

            runtime_parent = Path(fake_home) / ".tasknexus" / "ai-runtime"
            if runtime_parent.exists():
                self.assertEqual(list(runtime_parent.glob("run_*")), [])
            for root_dir in (fake_home, fake_cwd):
                for file_path in Path(root_dir).rglob("*"):
                    if file_path.is_file():
                        content = file_path.read_text(encoding="utf-8", errors="ignore")
                        for secret in ("super-secret-api-key", "vpnpwd-secret", "mcp-bearer-token-12345"):
                            self.assertNotIn(secret, content)

            auth_launcher, _ = build_client_agent_launcher(
                run_id="100",
                session_id="42",
                workspace_name="ws-real",
                provider_key="fake",
                argv=[sys.executable, "-c", "import os; print(os.environ['HOME'] + '|' + os.getcwd())"],
                stdin=None,
                env={},
                temp_files=[],
                timeout_seconds=30,
                cwd_mode="workspace",
                home_mode="provider_auth",
            )
            auth_done = subprocess.run(
                [sys.executable, "-c", auth_launcher],
                cwd=fake_cwd,
                env={**os.environ, "HOME": fake_home, "USERPROFILE": fake_home},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(auth_done.returncode, 0, auth_done.stderr)
            lines = [
                json.loads(line[len(EVENT_FRAME_PREFIX):])["line"]
                for line in auth_done.stdout.splitlines()
                if line.startswith(EVENT_FRAME_PREFIX) and json.loads(line[len(EVENT_FRAME_PREFIX):]).get("type") == "stdout"
            ]
            reported_home, reported_cwd = lines[0].split("|", 1)
            self.assertEqual(os.path.realpath(reported_home), os.path.realpath(os.path.join(fake_home, ".tasknexus", "ai-auth", "fake")))
            self.assertEqual(os.path.realpath(reported_cwd), os.path.realpath(fake_cwd))

            legacy_bin = Path(fake_home) / ".tasknexus" / "modules" / "bin"
            legacy_bin.mkdir(parents=True, exist_ok=True)
            agent_bin = Path(fake_cwd) / "agent_modules_bin"
            agent_bin.mkdir(parents=True, exist_ok=True)
            path_launcher, _ = build_client_agent_launcher(
                run_id="101",
                session_id="43",
                workspace_name="ws-real",
                provider_key="fake",
                argv=[sys.executable, "-c", "import os; print(os.environ.get('PATH', ''))"],
                stdin=None,
                env={},
                temp_files=[],
                timeout_seconds=30,
                cwd_mode="workspace",
                home_mode="session",
            )
            path_done = subprocess.run(
                [sys.executable, "-c", path_launcher],
                cwd=fake_cwd,
                env={
                    **os.environ,
                    "HOME": fake_home,
                    "USERPROFILE": fake_home,
                    "TASKNEXUS_MODULES_BIN": str(agent_bin),
                },
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(path_done.returncode, 0, path_done.stderr)
            path_lines = [
                json.loads(line[len(EVENT_FRAME_PREFIX):])["line"]
                for line in path_done.stdout.splitlines()
                if line.startswith(EVENT_FRAME_PREFIX) and json.loads(line[len(EVENT_FRAME_PREFIX):]).get("type") == "stdout"
            ]
            effective_parts = path_lines[0].split(os.pathsep)
            self.assertEqual(effective_parts[0], str(agent_bin))

    def test_runtime_module_provider_and_after_save(self):
        provider = AiRuntimeModuleProvider()
        self.assertEqual(provider.get_module_specs({"features": ["autotest"], "os": "linux"}), [])
        win_specs = provider.get_module_specs({"features": ["ai"], "os": "windows"})
        self.assertEqual(win_specs[0]["id"], "runtime.node")
        self.assertEqual(win_specs[0]["bins"], {"node": "node.exe", "npm": "npm.cmd"})
        linux_specs = provider.get_module_specs({"features": ["ai"], "os": "linux"})
        self.assertEqual(linux_specs[0]["bins"], {"node": "bin/node", "npm": "bin/npm"})

        self.save_global({"execution": {"node_version": ""}, "agents": []})
        self.assertEqual(provider.get_module_specs({"features": ["ai"], "os": "linux"}), [])

        catalog = provider.get_module_catalog()
        self.assertEqual(set(catalog[0]["urls_by_platform"].keys()), {"windows-x64", "linux-x64", "darwin-arm64"})
        self.assertEqual(catalog[0]["default_version"], "24.11.0")
        self.assertEqual(catalog[0]["configured_version"], "")

        self.modules.agents[2] = {"id": 2, "name": "offline", "status": "OFFLINE", "features": ["ai"]}
        self.modules.synced.clear()
        AiGlobalConfigHandler().after_save({})
        self.assertEqual(self.modules.synced, [1])

        self.save_global({"execution": {"node_version": "", "default_timeout_seconds": 180}, "agents": []})
        before = PluginGlobalConfig.objects.get(plugin_id="ai").config
        self.modules.synced.clear()
        saved = provider.set_module_version("runtime.node", "24.11.0")
        self.assertEqual(saved, "24.11.0")
        after = PluginGlobalConfig.objects.get(plugin_id="ai").config
        self.assertEqual(after["execution"]["node_version"], "24.11.0")
        self.assertEqual(after["execution"]["default_timeout_seconds"], before["execution"]["default_timeout_seconds"])
        self.assertEqual(self.modules.synced, [1])
        self.assertEqual(provider.get_module_catalog()[0]["configured_version"], "24.11.0")

        self.modules.synced.clear()
        cleared = provider.set_module_version("runtime.node", "")
        self.assertEqual(cleared, "")
        self.assertEqual(PluginGlobalConfig.objects.get(plugin_id="ai").config["execution"]["node_version"], "")
        self.assertEqual(self.modules.synced, [1])

        with self.assertRaises(ValueError):
            provider.set_module_version("runtime.python", "3.12.0")

    def test_migration_0011_marks_legacy_sessions_and_pins_client_agent(self):
        migration = importlib.import_module("tasknexus_ai.migrations.0011_machine_accounts_and_drop_relay")
        no_agent = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="")
        no_runs = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        old_runner = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        AgentRun.objects.create(
            session=old_runner,
            user=self.dev,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            execution_target="runner",
        )
        ws_session = ChatSession.objects.create(user=self.dev, project_id=self.project.id, agent_id="fake-main")
        AgentRun.objects.create(
            session=ws_session,
            user=self.dev,
            project_id=self.project.id,
            agent_id="fake-main",
            provider="fake",
            execution_target="client_agent:7:ws_build",
        )

        migration.mark_legacy_runner_sessions(apps, None)
        for session in (no_agent, no_runs, old_runner):
            session.refresh_from_db()
            self.assertTrue(session.legacy)
            self.assertIsNone(session.client_agent_id)
        ws_session.refresh_from_db()
        self.assertFalse(ws_session.legacy)
        self.assertEqual(ws_session.client_agent_id, 7)

    def test_no_forbidden_legacy_symbols_in_ai_backend(self):
        package_root = Path(__file__).resolve().parent
        forbidden = (
            "relay_gateway",
            "AiVirtualKey",
            "sk-tn-",
            "runner_url",
            "remote_runner",
            "TASKNEXUS_AI_RELAY_TOKEN",
        )
        for py_file in sorted(package_root.rglob("*.py")):
            if "migrations" in py_file.parts or "__pycache__" in py_file.parts:
                continue
            if py_file.name in {"tests.py", "test_unified_agent.py"}:
                continue
            content = py_file.read_text(encoding="utf-8")
            for symbol in forbidden:
                self.assertNotIn(symbol, content, f"{py_file} 包含禁止符号 {symbol}")

    def test_workspace_scoped_temp_files_expand_secrets_cleanup_and_restore(self):
        from tasknexus_ai.runners.base import TransportError, validate_temp_files

        with self.assertRaises(TransportError):
            validate_temp_files([{"rel_path": "a.json", "content": "{}", "scope": "invalid"}])

        validated = validate_temp_files(
            [
                {
                    "rel_path": ".agents/plugins/__tasknexus_dynamic_mcp__/plugin.json",
                    "content": json.dumps({"name": "__tasknexus_dynamic_mcp__"}),
                    "mode": "0600",
                    "scope": "workspace",
                },
                {
                    "rel_path": ".agents/plugins/__tasknexus_dynamic_mcp__/mcp_config.json",
                    "content": json.dumps(
                        {
                            "mcpServers": {
                                "tasknexus": {
                                    "serverUrl": "https://tn.example.com/mcp",
                                    "disabled": False,
                                    "headers": {"Authorization": "Bearer ws-mcp-secret-99999"},
                                }
                            }
                        }
                    ),
                    "mode": "0600",
                    "scope": "workspace",
                },
            ]
        )
        self.assertEqual([item["scope"] for item in validated], ["workspace", "workspace"])

        probe_script = (
            "import json, os, sys; "
            "print(json.dumps({"
            "'plugin': open('.agents/plugins/__tasknexus_dynamic_mcp__/plugin.json', encoding='utf-8').read(), "
            "'mcp': open('.agents/plugins/__tasknexus_dynamic_mcp__/mcp_config.json', encoding='utf-8').read()"
            "})); "
            "sys.exit(int(sys.argv[1]))"
        )
        launcher, dispatch_env = build_client_agent_launcher(
            run_id="101",
            session_id="43",
            workspace_name="android_1",
            provider_key="antigravity",
            argv=[sys.executable, "-c", probe_script, "2"],
            stdin="",
            env={},
            temp_files=validated,
            timeout_seconds=30,
            cwd_mode="workspace",
            home_mode="provider_auth",
        )
        self.assertNotIn("ws-mcp-secret-99999", launcher)

        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as fake_cwd:
            existing_agents_dir = Path(fake_cwd) / ".agents"
            existing_agents_dir.mkdir(parents=True)
            existing_keep_file = existing_agents_dir / "keep.txt"
            existing_keep_file.write_text("keep-me", encoding="utf-8")

            proc_env = {**os.environ, **dispatch_env, "HOME": fake_home, "USERPROFILE": fake_home}
            completed = subprocess.run(
                [sys.executable, "-c", launcher],
                cwd=fake_cwd,
                env=proc_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            stdout_events = []
            for line in completed.stdout.splitlines():
                if line.startswith(EVENT_FRAME_PREFIX):
                    event = json.loads(line[len(EVENT_FRAME_PREFIX):])
                    if event.get("type") == "stdout":
                        stdout_events.append(json.loads(event["line"]))
            self.assertEqual(len(stdout_events), 1)
            self.assertIn("ws-mcp-secret-99999", stdout_events[0]["mcp"])
            self.assertIn("__tasknexus_dynamic_mcp__", stdout_events[0]["plugin"])

            self.assertFalse((existing_agents_dir / "plugins").exists())
            self.assertEqual(existing_keep_file.read_text(encoding="utf-8"), "keep-me")

            existing_plugin_dir = existing_agents_dir / "plugins" / "__tasknexus_dynamic_mcp__"
            existing_plugin_dir.mkdir(parents=True)
            existing_mcp = existing_plugin_dir / "mcp_config.json"
            existing_mcp.write_text('{"original": true}', encoding="utf-8")
            restore_completed = subprocess.run(
                [sys.executable, "-c", launcher],
                cwd=fake_cwd,
                env=proc_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(restore_completed.returncode, 0, restore_completed.stderr)
            self.assertEqual(existing_mcp.read_text(encoding="utf-8"), '{"original": true}')
            self.assertFalse((existing_plugin_dir / "plugin.json").exists())
