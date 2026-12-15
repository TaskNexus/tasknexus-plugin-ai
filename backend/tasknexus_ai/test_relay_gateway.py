from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch

import httpx
from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import AsyncClient, override_settings
from rest_framework.test import APITransactionTestCase
from rest_framework_simplejwt.tokens import RefreshToken

from plugin_system.crypto import encrypt_secret
from plugin_system.models import PluginGlobalConfig
from plugin_system.sdk.services import register_service, unregister_service
from projects.models import Project, ProjectMember, ProjectPluginConfig
from users.models import User
from users.personal_access_tokens import create_personal_access_token

from .config_schema import AGENT_SECRET_PREFIX, PLUGIN_ID
from .models import AiGatewayUsageLog, AiVirtualKey
from .runners.client_agent import ClientAgentTransport, build_client_agent_launcher
from .services import AgentRunError, runtime_service


class _StubProvider:
    def __init__(self, key: str, secret_keys: list[str], url_key: str):
        self._key = key
        self._secret_keys = secret_keys
        self._url_key = url_key

    def get_metadata(self):
        return {
            "provider": self._key,
            "display_name": self._key.title(),
            "default_executable": self._key,
            "supports_native_session": True,
            "supports_model_override": True,
            "supports_dynamic_mcp": True,
            "supported_presets": {"execution_mode": ["read_only", "workspace_edit", "auto"]},
            "credential_fields": [
                {"key": key, "label": key, "type": "secret"} for key in self._secret_keys
            ]
            + [{"key": self._url_key, "label": "URL", "type": "url"}],
            "secret_env_keys": list(self._secret_keys),
            "option_fields": [
                {
                    "key": "permission_mode",
                    "type": "select",
                    "scope": "runtime",
                    "choices": [{"value": "default"}, {"value": "plan"}, {"value": "bypassPermissions"}],
                    "default": "default",
                    "dangerous_values": ["bypassPermissions"],
                }
            ],
        }

    def resolve_presets(self, presets):
        mode = str(presets.get("execution_mode") or "")
        if mode == "read_only":
            return {"permission_mode": "plan"}
        if mode == "auto":
            return {"permission_mode": "bypassPermissions"}
        return {}

    def create_parse_state(self):
        return {}

    def build_command(self, request):
        return {"argv": [request["executable"], "-p"], "stdin": request["prompt"]}

    def parse_stdout_line(self, line, state):
        return [{"type": "delta", "text": line}] if line else []

    def finalize(self, return_code, stderr_text, state):
        return []


class _FakeUpstreamResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ):
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {"content-type": "application/json"})
        self._chunks = list(chunks or [b"{}"])
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class _FakeAsyncClient:
    def __init__(self, handler, proxy_url: str = ""):
        self._handler = handler
        self.proxy_url = proxy_url
        self.is_closed = False

    def build_request(self, method: str, url: str, headers=None, content=None):
        return httpx.Request(method, url, headers=headers, content=content)

    async def send(self, request: httpx.Request, stream: bool = True):
        return self._handler(request, self.proxy_url)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class AiRelayGatewayTests(APITransactionTestCase):
    def setUp(self):
        cache.clear()
        self.dev = User.objects.create_user(username="gw_dev", password="pw")
        self.reporter = User.objects.create_user(username="gw_reporter", password="pw")
        self.project = Project.objects.create(name="GW Project", created_by=self.dev)
        self.other_project = Project.objects.create(name="Other Project", created_by=self.dev)
        ProjectMember.objects.create(project=self.project, user=self.dev, role="DEVELOPER")
        ProjectMember.objects.create(project=self.project, user=self.reporter, role="REPORTER")
        ProjectMember.objects.create(project=self.other_project, user=self.dev, role="DEVELOPER")

        for key, secret_keys, url_key in (
            ("claude", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"], "ANTHROPIC_BASE_URL"),
            ("codex", ["OPENAI_API_KEY", "CODEX_API_KEY"], "OPENAI_BASE_URL"),
            ("gemini", ["GEMINI_API_KEY", "GOOGLE_API_KEY"], "GOOGLE_GEMINI_BASE_URL"),
            ("deepseek", ["DEEPSEEK_API_KEY"], "DEEPSEEK_BASE_URL"),
        ):
            service_name = f"ai.provider.{key}"
            register_service(service_name, _StubProvider(key, secret_keys, url_key))
            self.addCleanup(unregister_service, service_name)

        PluginGlobalConfig.objects.update_or_create(
            plugin_id=PLUGIN_ID,
            defaults={
                "config": {
                    "execution": {
                        "mode": "local",
                        "runner_url": "http://ai-agent-runner:8790",
                        "runners": {"vpn": {"label": "VPN", "url": "http://ai-agent-runner-vpn:8790", "vpn": True}},
                        "default_timeout_seconds": 300,
                        "max_timeout_seconds": 600,
                        "max_concurrency": 4,
                        "max_runs_per_user": 2,
                        "max_automation_concurrency": 8,
                    },
                    "agents": [
                        {
                            "id": "autotest-local",
                            "name": "Local Ollama Claude",
                            "provider": "claude",
                            "enabled": True,
                            "runner": "",
                            "default_model": "qwen3-coder",
                            "available_models": ["qwen3-coder"],
                            "credentials": {"ANTHROPIC_BASE_URL": "http://192.168.110.215:11434"},
                            "env": {},
                            "options": {},
                        },
                        {
                            "id": "claude-cloud",
                            "name": "Claude Cloud",
                            "provider": "claude",
                            "enabled": True,
                            "runner": "",
                            "default_model": "claude-sonnet-4-6",
                            "available_models": ["claude-sonnet-4-6"],
                            "credentials": {},
                            "env": {},
                            "options": {},
                        },
                        {
                            "id": "codex-main",
                            "name": "Codex Main",
                            "provider": "codex",
                            "enabled": True,
                            "runner": "",
                            "default_model": "gpt-5.3-codex",
                            "available_models": ["gpt-5.3-codex"],
                            "credentials": {},
                            "env": {},
                            "options": {},
                        },
                        {
                            "id": "gemini",
                            "name": "Gemini VPN",
                            "provider": "gemini",
                            "enabled": True,
                            "runner": "vpn",
                            "default_model": "gemini-2.5-flash",
                            "available_models": ["gemini-2.5-flash", "gemini-2.5-pro"],
                            "credentials": {},
                            "env": {},
                            "options": {},
                        },
                    ],
                },
                "secrets": {
                    f"{AGENT_SECRET_PREFIX}claude-cloud:ANTHROPIC_API_KEY": encrypt_secret("sk-ant-real-secret"),
                    f"{AGENT_SECRET_PREFIX}codex-main:OPENAI_API_KEY": encrypt_secret("sk-openai-real-secret"),
                    f"{AGENT_SECRET_PREFIX}gemini:GEMINI_API_KEY": encrypt_secret("AIza-real-gemini-secret"),
                },
            },
        )

    def _jwt_headers(self, user: User) -> dict[str, str]:
        token = str(RefreshToken.for_user(user).access_token)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    async def _consume_response(self, response) -> bytes:
        if getattr(response, "streaming", False):
            parts = []
            async for chunk in response.streaming_content:
                parts.append(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8"))
            return b"".join(parts)
        return response.content

    def test_virtual_key_lifecycle_models_and_revoke_invalidates_cache(self):
        create_resp = self.client.post(
            "/api/ai/gateway/keys/",
            {
                "project_id": self.project.id,
                "name": "开发者测试密钥",
                "allowed_models": ["qwen3-coder", "gpt-5.3-codex"],
                "rpm_limit": 5,
                "max_total_tokens": 5000,
                "expires_days": 30,
            },
            format="json",
            **self._jwt_headers(self.dev),
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.json())
        raw_key = create_resp.json()["key"]
        key_id = create_resp.json()["virtual_key"]["id"]
        self.assertTrue(raw_key.startswith("sk-tn-"))

        list_resp = self.client.get(
            f"/api/ai/gateway/keys/?project_id={self.project.id}",
            **self._jwt_headers(self.dev),
        )
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(len(list_resp.json()["keys"]), 1)
        self.assertTrue(any(item["id"] == "autotest-local" and item["relay_supported"] for item in list_resp.json()["agents"]))

        async def _call_models():
            async_client = AsyncClient()
            return await async_client.get(
                "/api/stream/ai/gateway/v1/models",
                headers={"Authorization": f"Bearer {raw_key}"},
            )

        models_resp = async_to_sync(_call_models)()
        self.assertEqual(models_resp.status_code, 200)
        model_ids = [item["id"] for item in models_resp.json()["data"]]
        self.assertEqual(model_ids, ["qwen3-coder", "gpt-5.3-codex"])

        revoke_resp = self.client.post(
            f"/api/ai/gateway/keys/{key_id}/revoke/",
            {"project_id": self.project.id},
            format="json",
            **self._jwt_headers(self.dev),
        )
        self.assertEqual(revoke_resp.status_code, 200)
        self.assertEqual(revoke_resp.json()["virtual_key"]["status"], "revoked")

        after_revoke = async_to_sync(_call_models)()
        self.assertEqual(after_revoke.status_code, 401)

    def test_passthrough_ollama_keyless_and_gemini_vpn_strip_query_key(self):
        create_resp = self.client.post(
            "/api/ai/gateway/keys/",
            {"project_id": self.project.id, "name": "全模型密钥", "rpm_limit": 20},
            format="json",
            **self._jwt_headers(self.dev),
        )
        raw_key = create_resp.json()["key"]
        captured: list[dict] = []

        def fake_handler(request: httpx.Request, proxy_url: str):
            captured.append(
                {
                    "url": str(request.url),
                    "headers": dict(request.headers),
                    "proxy_url": proxy_url,
                    "body": request.content.decode("utf-8", errors="replace"),
                }
            )
            if "192.168.110.215:11434" in str(request.url):
                return _FakeUpstreamResponse(
                    status_code=200,
                    headers={"content-type": "text/event-stream"},
                    chunks=[
                        b'data: {"type":"message_start","message":{"model":"qwen3-coder","usage":{"input_tokens":100,"cache_read_input_tokens":20}}}\n\n',
                        b'data: {"type":"message_delta","usage":{"output_tokens":40}}\n\n',
                    ],
                )
            return _FakeUpstreamResponse(
                status_code=200,
                headers={"content-type": "text/event-stream"},
                chunks=[
                    b'data: {"modelVersion":"gemini-2.5-flash","usageMetadata":{"promptTokenCount":80,"candidatesTokenCount":30,"cachedContentTokenCount":10,"totalTokenCount":110}}\n\n',
                ],
            )

        class FakeVpn:
            def proxy_url(self):
                return "http://vpn-gateway.tasknexus.svc:7890"

            def is_ready(self):
                return True

        register_service("vpn.egress", FakeVpn())
        self.addCleanup(unregister_service, "vpn.egress")

        async def _run():
            async_client = AsyncClient()
            with patch(
                "tasknexus_ai.services.relay_gateway._get_httpx_client",
                side_effect=lambda proxy_url: _FakeAsyncClient(fake_handler, proxy_url),
            ):
                r1 = await async_client.post(
                    f"/api/stream/ai/relay/projects/{self.project.id}/autotest-local/v1/messages",
                    data=json.dumps({"model": "qwen3-coder", "stream": True, "messages": []}),
                    content_type="application/json",
                    headers={"x-api-key": raw_key},
                )
                body1 = await self._consume_response(r1)
                r2 = await async_client.post(
                    f"/api/stream/ai/relay/projects/{self.project.id}/gemini/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse&key={raw_key}",
                    data=json.dumps({"contents": []}),
                    content_type="application/json",
                )
                body2 = await self._consume_response(r2)
            return r1.status_code, body1, r2.status_code, body2

        status1, _body1, status2, _body2 = async_to_sync(_run)()
        self.assertEqual(status1, 200)
        self.assertEqual(status2, 200)
        self.assertEqual(len(captured), 2)

        ollama_req = captured[0]
        self.assertEqual(ollama_req["url"], "http://192.168.110.215:11434/v1/messages")
        self.assertEqual(ollama_req["proxy_url"], "")
        self.assertNotIn("x-api-key", ollama_req["headers"])
        self.assertNotIn("authorization", ollama_req["headers"])

        gemini_req = captured[1]
        self.assertEqual(
            gemini_req["url"],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
        )
        self.assertEqual(gemini_req["proxy_url"], "http://vpn-gateway.tasknexus.svc:7890")
        self.assertEqual(gemini_req["headers"]["x-goog-api-key"], "AIza-real-gemini-secret")
        self.assertNotIn("key=", gemini_req["url"])

        logs = list(AiGatewayUsageLog.objects.filter(project_id=self.project.id).order_by("id"))
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[0].input_tokens, 120)
        self.assertEqual(logs[0].output_tokens, 40)
        self.assertEqual(logs[0].cache_read_tokens, 20)
        self.assertEqual(logs[0].total_tokens, 160)
        self.assertEqual(logs[1].input_tokens, 80)
        self.assertEqual(logs[1].output_tokens, 30)
        self.assertEqual(logs[1].total_tokens, 110)

        usage_resp = self.client.get(
            f"/api/ai/gateway/usage/?project_id={self.project.id}&days=7",
            **self._jwt_headers(self.dev),
        )
        self.assertEqual(usage_resp.status_code, 200)
        self.assertEqual(usage_resp.json()["summary"]["total_requests"], 2)
        self.assertEqual(usage_resp.json()["summary"]["total_tokens"], 270)

    def test_unified_gateway_prefix_routing_codex_dedupe_pat_rbac_and_limits(self):
        dev_pat_raw, _ = create_personal_access_token(self.dev, name="dev-pat")
        rep_pat_raw, _ = create_personal_access_token(self.reporter, name="rep-pat")
        captured: list[dict] = []

        def fake_handler(request: httpx.Request, proxy_url: str):
            captured.append(
                {
                    "url": str(request.url),
                    "headers": dict(request.headers),
                    "body": json.loads(request.content.decode("utf-8")),
                }
            )
            return _FakeUpstreamResponse(
                status_code=200,
                headers={"content-type": "text/event-stream"},
                chunks=[
                    b'data: {"type":"response.completed","response":{"model":"gpt-5.3-codex","usage":{"input_tokens":50,"output_tokens":25,"total_tokens":75}}}\n\n',
                ],
            )

        async def _run_pat_and_unified():
            async_client = AsyncClient()
            with patch(
                "tasknexus_ai.services.relay_gateway._get_httpx_client",
                side_effect=lambda proxy_url: _FakeAsyncClient(fake_handler, proxy_url),
            ):
                denied = await async_client.post(
                    "/api/stream/ai/gateway/v1/responses",
                    data=json.dumps({"model": "codex-main/gpt-5.3-codex", "input": "hi"}),
                    content_type="application/json",
                    headers={
                        "Authorization": f"Bearer {rep_pat_raw}",
                        "X-TaskNexus-Project-Id": str(self.project.id),
                    },
                )
                ok = await async_client.post(
                    "/api/stream/ai/gateway/v1/responses",
                    data=json.dumps({"model": "codex-main/gpt-5.3-codex", "input": "hi", "stream": True}),
                    content_type="application/json",
                    headers={
                        "Authorization": f"Bearer {dev_pat_raw}",
                        "X-TaskNexus-Project-Id": str(self.project.id),
                    },
                )
                await self._consume_response(ok)
                ssrf = await async_client.post(
                    f"/api/stream/ai/relay/projects/{self.project.id}/codex-main/../etc/passwd",
                    data="{}",
                    content_type="application/json",
                    headers={"Authorization": f"Bearer {dev_pat_raw}"},
                )
            return denied.status_code, ok.status_code, ssrf.status_code

        denied_status, ok_status, ssrf_status = async_to_sync(_run_pat_and_unified)()
        self.assertEqual(denied_status, 403)
        self.assertEqual(ok_status, 200)
        self.assertEqual(ssrf_status, 400)
        self.assertEqual(captured[0]["url"], "https://api.openai.com/v1/responses")
        self.assertEqual(captured[0]["body"]["model"], "gpt-5.3-codex")
        self.assertEqual(captured[0]["headers"]["authorization"], "Bearer sk-openai-real-secret")

        create_resp = self.client.post(
            "/api/ai/gateway/keys/",
            {
                "project_id": self.project.id,
                "name": "限流预算密钥",
                "agent_id": "codex-main",
                "rpm_limit": 1,
                "max_total_tokens": 50,
            },
            format="json",
            **self._jwt_headers(self.dev),
        )
        limited_key = create_resp.json()["key"]

        async def _test_rpm_and_budget():
            async_client = AsyncClient()
            with patch(
                "tasknexus_ai.services.relay_gateway._get_httpx_client",
                side_effect=lambda proxy_url: _FakeAsyncClient(fake_handler, proxy_url),
            ):
                first = await async_client.post(
                    "/api/stream/ai/gateway/v1/responses",
                    data=json.dumps({"model": "gpt-5.3-codex", "input": "1", "stream": True}),
                    content_type="application/json",
                    headers={"Authorization": f"Bearer {limited_key}"},
                )
                await self._consume_response(first)
                second = await async_client.post(
                    "/api/stream/ai/gateway/v1/responses",
                    data=json.dumps({"model": "gpt-5.3-codex", "input": "2"}),
                    content_type="application/json",
                    headers={"Authorization": f"Bearer {limited_key}"},
                )
                wrong_proj = await async_client.post(
                    f"/api/stream/ai/relay/projects/{self.other_project.id}/codex-main/v1/responses",
                    data=json.dumps({"model": "gpt-5.3-codex"}),
                    content_type="application/json",
                    headers={"Authorization": f"Bearer {limited_key}"},
                )
            return first.status_code, second.status_code, wrong_proj.status_code

        s1, s2, s3 = async_to_sync(_test_rpm_and_budget)()
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 429)
        self.assertEqual(s3, 403)

    def test_workspace_dangerous_mode_blocked_until_project_opt_in(self):
        with self.assertRaises(AgentRunError) as ctx:
            runtime_service.start_run(
                user=self.dev,
                project_id=self.project.id,
                agent_id="claude-cloud",
                prompt="危险模式测试",
                execution_mode="auto",
                source="pipeline",
                trusted_internal=True,
                execution_target="client_agent:1:ws_android",
                relay_virtual_key="sk-tn-temp-key",
            )
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "workspace_dangerous_mode_forbidden")

        ProjectPluginConfig.objects.update_or_create(
            project=self.project,
            plugin_id=PLUGIN_ID,
            defaults={"config": {"allow_workspace_dangerous_mode": True}, "secrets": {}},
        )
        with patch.object(runtime_service, "_enqueue"):
            run, _ = runtime_service.start_run(
                user=self.dev,
                project_id=self.project.id,
                agent_id="claude-cloud",
                prompt="显式允许危险模式测试",
                execution_mode="auto",
                source="pipeline",
                trusted_internal=True,
                execution_target="client_agent:1:ws_android",
                relay_virtual_key="sk-tn-temp-key",
            )
        self.assertEqual(run.execution_target, "client_agent:1:ws_android")

    def test_client_agent_transport_b2_chunk_buffering_b3_zero_secrets_and_m3_dir_isolation(self):
        code, dispatch_env = build_client_agent_launcher(
            run_id="42",
            session_id="99",
            workspace_name="android_1",
            provider_key="gemini",
            argv=[sys.executable, "-c", "import os,sys; print(os.environ.get('GEMINI_API_KEY','')); print(os.environ.get('HOME','')); print(open(os.environ['GEMINI_CLI_SYSTEM_SETTINGS_PATH']).read())"],
            stdin="hello",
            env={
                "GEMINI_API_KEY": "sk-tn-supersecretkey12345",
                "GOOGLE_GEMINI_BASE_URL": "http://wf.devops.gem.io/api/stream/ai/relay/projects/1/gemini",
                "GEMINI_CLI_SYSTEM_SETTINGS_PATH": "__TN_RUNTIME_DIR__/gemini_settings.json",
            },
            temp_files=[
                {
                    "rel_path": "gemini_settings.json",
                    "content": json.dumps(
                        {
                            "mcpServers": {
                                "tasknexus": {
                                    "httpUrl": "http://wf.devops.gem.io/mcp",
                                    "headers": {"Authorization": "Bearer tnpat_secret_token_xyz"},
                                    "trust": True,
                                }
                            }
                        }
                    ),
                    "mode": "0600",
                }
            ],
            timeout_seconds=60,
        )
        self.assertNotIn("sk-tn-supersecretkey12345", code)
        self.assertNotIn("tnpat_secret_token_xyz", code)
        self.assertNotIn("Bearer ", code)
        self.assertEqual(dispatch_env["TASKNEXUS_AI_RELAY_TOKEN"], "sk-tn-supersecretkey12345")
        self.assertTrue(any(v == "Bearer tnpat_secret_token_xyz" for k, v in dispatch_env.items() if k.startswith("TASKNEXUS_AI_SECRET_")))

        with tempfile.TemporaryDirectory() as fake_home, tempfile.TemporaryDirectory() as fake_ws:
            proc_env = dict(os.environ)
            proc_env["HOME"] = fake_home
            proc_env["USERPROFILE"] = fake_home
            proc_env.update(dispatch_env)
            completed = subprocess.run(
                [sys.executable, "-c", code],
                cwd=fake_ws,
                env=proc_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            self.assertEqual(os.listdir(fake_ws), [])
            self.assertFalse(os.path.exists(os.path.join(fake_home, ".tasknexus", "ai-runtime", "run_42")))
            gemini_home_settings = os.path.join(
                fake_home, ".tasknexus", "ai-sessions", "android_1", "s_99", ".gemini", "settings.json"
            )
            self.assertTrue(os.path.isfile(gemini_home_settings))
            parsed_gemini_settings = json.loads(open(gemini_home_settings, encoding="utf-8").read())
            self.assertFalse(parsed_gemini_settings["general"]["enableAutoUpdate"])
            self.assertFalse(parsed_gemini_settings["general"]["enableAutoUpdateNotification"])
            self.assertFalse(parsed_gemini_settings["telemetry"]["enabled"])
            self.assertEqual(parsed_gemini_settings["security"]["auth"]["selectedType"], "gemini-api-key")

            raw_output = completed.stdout
            self.assertIn("sk-tn-supersecretkey12345", raw_output)
            self.assertIn("Bearer tnpat_secret_token_xyz", raw_output)

            codex_code, codex_dispatch_env = build_client_agent_launcher(
                run_id="43",
                session_id="100",
                workspace_name="android_1",
                provider_key="codex",
                argv=[sys.executable, "-c", "import os; print(os.environ.get('CODEX_API_KEY',''))"],
                stdin=None,
                env={
                    "OPENAI_API_KEY": "sk-tn-codexsecret999",
                    "CODEX_API_KEY": "sk-tn-codexsecret999",
                    "OPENAI_BASE_URL": "http://wf.devops.gem.io/api/stream/ai/relay/projects/1/codex/v1",
                },
                temp_files=[],
                timeout_seconds=60,
            )
            self.assertNotIn("sk-tn-codexsecret999", codex_code)
            codex_env = dict(os.environ)
            codex_env["HOME"] = fake_home
            codex_env["USERPROFILE"] = fake_home
            codex_env.update(codex_dispatch_env)
            codex_proc = subprocess.run(
                [sys.executable, "-c", codex_code],
                cwd=fake_ws,
                env=codex_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            self.assertIn("sk-tn-codexsecret999", codex_proc.stdout)
            codex_toml = os.path.join(
                fake_home, ".tasknexus", "ai-sessions", "android_1", "s_100", ".codex", "config.toml"
            )
            self.assertTrue(os.path.isfile(codex_toml))
            toml_text = open(codex_toml, encoding="utf-8").read()
            self.assertIn('model_provider = "tasknexus"', toml_text)
            self.assertIn("supports_websockets = false", toml_text)
            self.assertIn("http://wf.devops.gem.io/api/stream/ai/relay/projects/1/codex/v1", toml_text)

        class SplitChunkTaskRunner:
            def dispatch_streaming_code_task(self, **kwargs):
                return {"task_id": 777}

            def iter_task_stream(self, task_id, *, timeout_seconds):
                yield {"type": "chunk", "text": '[2026-12-15T10:00:00.100] __TN_AI_EVT__ {"type":"std'}
                yield {"type": "chunk", "text": 'out","line":"chunked_ok"}\n[2026-12-15T10:00:00.200] __TN_AI_EVT__ {"type":"exit","return_code":0,"timed_out":false,"cancelled":false,"stderr_tail":""}\n'}
                yield {"type": "eof", "status": "COMPLETED", "exit_code": 0, "error": ""}

            def cancel_task(self, task_id):
                return True

        register_service("client_agent.task_runner", SplitChunkTaskRunner())
        self.addCleanup(unregister_service, "client_agent.task_runner")

        transport = ClientAgentTransport(1, "android_1", session_id=99, provider_key="claude")
        events = list(
            transport.run(
                run_id="42",
                argv=["claude", "-p"],
                stdin="hi",
                cwd="/ignored",
                home="/ignored",
                env={"ANTHROPIC_API_KEY": "sk-tn-chunktest123456"},
                timeout_seconds=60,
            )
        )
        self.assertEqual(events[0], {"type": "stdout", "line": "chunked_ok"})
        self.assertEqual(events[1]["type"], "exit")
        self.assertEqual(events[1]["return_code"], 0)
