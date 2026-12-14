"""backend/tasknexus_ai/runners 的单元测试：RemoteHttpTransport 对接真实 server.py，LocalTransport 本地执行。

运行：python -m unittest discover -s runner/tests -v（需要 requests；gevent 用例在装了 gevent 时才运行）
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import helpers
from helpers import TOKEN, pid_alive, runner_server, wait_until

runners = helpers.import_runners()
from tasknexus_ai.runners import base as runners_base  # noqa: E402
from tasknexus_ai.runners import local as runners_local  # noqa: E402
from tasknexus_ai.runners import (  # noqa: E402
    LocalTransport,
    RemoteHttpTransport,
    TransportBusy,
    TransportError,
    get_transport,
)

RUNNERS_DIR = os.path.join(helpers.BACKEND_DIR, "tasknexus_ai", "runners")
HAS_GEVENT = importlib.util.find_spec("gevent") is not None


def child_pid(event):
    data = helpers.stdout_json(event)
    return data.get("child") if isinstance(data, dict) else None


class PackageTests(unittest.TestCase):
    def test_exports(self):
        for name in ("get_transport", "TransportError", "TransportBusy"):
            self.assertTrue(hasattr(runners, name), name)
        self.assertTrue(issubclass(TransportBusy, TransportError))

    def test_only_stdlib_and_requests_imports(self):
        allowed = set(sys.stdlib_module_names) | {"requests", "__future__"}
        for filename in sorted(os.listdir(RUNNERS_DIR)):
            if not filename.endswith(".py"):
                continue
            with open(os.path.join(RUNNERS_DIR, filename), encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=filename)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    roots = [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    roots = [node.module.split(".")[0]]
                else:
                    continue
                for root in roots:
                    with self.subTest(file=filename, module=root):
                        self.assertIn(root, allowed)

    def test_rules_match_runner(self):
        self.assertEqual(runners_base.FORBIDDEN_ENV_KEYS, runner_server.FORBIDDEN_ENV_KEYS)
        self.assertEqual(runners_base.FORBIDDEN_ENV_PREFIXES, runner_server.FORBIDDEN_ENV_PREFIXES)
        self.assertEqual(runners_base.ENV_KEY_PATTERN.pattern, runner_server.ENV_KEY_PATTERN.pattern)
        self.assertEqual(runners_base.MAX_LINE_BYTES, runner_server.MAX_LINE_BYTES)
        self.assertEqual(runners_base.STDERR_TAIL_BYTES, runner_server.STDERR_TAIL_BYTES)
        self.assertEqual(runners_base.KILL_GRACE_SECONDS, runner_server.KILL_GRACE_SECONDS)
        self.assertEqual(runners_base.RUNTIME_TEMP_DIR_NAME, runner_server.RUNTIME_TEMP_DIR_NAME)

    def test_get_transport(self):
        transport = get_transport({"runner_url": "http://ai-agent-runner:8790/", "runner_token": "t"})
        self.assertIsInstance(transport, RemoteHttpTransport)
        self.assertEqual(transport.runner_url, "http://ai-agent-runner:8790")
        self.assertEqual(transport.runner_token, "t")
        self.assertEqual(transport.connect_timeout, 10)
        transport = get_transport({"mode": "remote_runner", "runner_url": "http://x", "runner_token": "t"})
        self.assertIsInstance(transport, RemoteHttpTransport)
        vpn_config = {
            "mode": "remote_runner",
            "runner_url": "http://ai-agent-runner:8790",
            "runner_token": "t",
            "runners": {
                "vpn": {"label": "VPN 出口", "url": "http://ai-agent-runner-vpn:8790/", "vpn": True},
            },
        }
        vpn_transport = get_transport(vpn_config, "runner:vpn")
        self.assertIsInstance(vpn_transport, RemoteHttpTransport)
        self.assertEqual(vpn_transport.runner_url, "http://ai-agent-runner-vpn:8790")
        with self.assertRaises(TransportError):
            get_transport(vpn_config, "runner:missing")
        self.assertIsInstance(get_transport({"mode": "local"}, "runner:vpn"), LocalTransport)
        self.assertIsInstance(get_transport({"mode": "local"}), LocalTransport)
        custom_local = get_transport({"mode": "local", "max_concurrency": 5})
        self.assertIsInstance(custom_local, LocalTransport)
        self.assertEqual(custom_local.max_concurrency, 5)
        with self.assertRaises(TransportError):
            LocalTransport(max_concurrency=0)
        for config in ({}, None, {"runner_url": "http://x"}, {"runner_token": "t"}, {"mode": "ssh"}):
            with self.subTest(config=config):
                with self.assertRaises(TransportError):
                    get_transport(config)

    def test_local_concurrency_default(self):
        self.assertEqual(runners_local.LOCAL_MAX_CONCURRENCY, 2)

    def test_local_health_and_auth_session(self):
        import tempfile

        transport = LocalTransport()
        health = transport.health()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["version"], "local")
        with tempfile.TemporaryDirectory() as temp_dir:
            home = os.path.join(temp_dir, "home-auth")
            session_id = f"local-auth-{int(time.time() * 1000)}"
            script = "import sys; print('URL:https://example.com/auth', flush=True); line=sys.stdin.readline().strip(); print('GOT:' + line, flush=True)"
            started = transport.start_auth_session(
                session_id=session_id,
                argv=[sys.executable, "-c", script],
                home=home,
                env={},
                timeout_seconds=15,
                use_pty=False,
            )
            self.assertEqual(started["status"], "running")
            collected = ""
            offset = 0
            sent = False
            final = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                snap = transport.poll_auth_session(session_id, offset=offset)
                collected += snap["output_chunk"]
                offset = snap["next_offset"]
                if not sent and "URL:https://example.com/auth" in collected:
                    transport.send_auth_input(session_id, data="token-xyz\n")
                    sent = True
                if snap["status"] != "running":
                    final = snap
                    break
                time.sleep(0.05)
            self.assertIsNotNone(final)
            self.assertEqual(final["status"], "succeeded", collected)
            self.assertIn("GOT:token-xyz", collected)


@unittest.skipUnless(helpers.IS_POSIX, "Runner 只支持 POSIX")
class RemoteHttpTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = helpers.RunnerFixture()
        cls.transport = RemoteHttpTransport(cls.fx.url, TOKEN)

    @classmethod
    def tearDownClass(cls):
        cls.fx.stop()

    def setUp(self):
        self.assertTrue(wait_until(lambda: self.fx.server.registry.active_count() == 0, timeout=10))

    def run_kwargs(self, *args, run_id=None, stdin=None, env=None, timeout=30, home=None, cwd=None):
        payload = self.fx.payload(list(args), run_id=run_id, stdin=stdin, env=env, timeout=timeout, home=home, cwd=cwd)
        return {
            "run_id": payload["run_id"],
            "argv": payload["argv"],
            "stdin": payload["stdin"],
            "cwd": payload["cwd"],
            "home": payload["home"],
            "env": payload["env"],
            "timeout_seconds": payload["timeout_seconds"],
        }

    def test_run_streams_events_in_order(self):
        events = list(self.transport.run(**self.run_kwargs("echo", "4", stdin="你好 transport")))
        self.assertEqual(events[0]["type"], "started")
        self.assertEqual(events[-1]["type"], "exit")
        self.assertEqual(events[-1]["return_code"], 4)
        stdout = [e["line"] for e in events if e["type"] == "stdout"]
        self.assertEqual(json.loads(stdout[0]), {"stdin": "你好 transport"})
        self.assertEqual(stdout[1:], ["line-1", "line-2"])
        self.assertEqual(events[-1]["stderr_tail"], "err-1")

    def test_long_line(self):
        size = runner_server.MAX_LINE_BYTES + 10
        events = list(self.transport.run(**self.run_kwargs("bigline", str(size))))
        stdout = [e["line"] for e in events if e["type"] == "stdout"]
        self.assertEqual([len(line) for line in stdout], [runner_server.MAX_LINE_BYTES, 5])

    def test_events_are_streamed_before_exit(self):
        kwargs = self.run_kwargs("sleep", timeout=30)
        iterator = self.transport.run(**kwargs)
        try:
            started = time.monotonic()
            self.assertEqual(next(iterator)["type"], "started")
            self.assertIsNotNone(child_pid(next(iterator)))
            self.assertLess(time.monotonic() - started, 10)
        finally:
            iterator.close()

    def test_bad_token(self):
        transport = RemoteHttpTransport(self.fx.url, "wrong")
        with self.assertRaises(TransportError) as ctx:
            list(transport.run(**self.run_kwargs("echo")))
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIsInstance(ctx.exception, TransportBusy)
        with self.assertRaises(TransportError):
            transport.cancel("x")
        with self.assertRaises(TransportError):
            transport.check(argv=["stubcli", "version"], home=self.fx.sandbox.home(), env={})

    def test_bad_request_carries_server_error(self):
        with self.assertRaises(TransportError) as ctx:
            list(self.transport.run(**self.run_kwargs("echo", env={"LD_PRELOAD": "x"})))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("LD_PRELOAD", str(ctx.exception))
        kwargs = self.run_kwargs("echo")
        kwargs["argv"] = ["/bin/sh", "-c", "id"]
        with self.assertRaises(TransportError) as ctx:
            list(self.transport.run(**kwargs))
        self.assertIn("白名单", str(ctx.exception))

    def test_busy_and_conflict(self):
        original = self.fx.config.max_concurrency
        self.fx.config.max_concurrency = 1
        kwargs = self.run_kwargs("sleep", timeout=60)
        iterator = self.transport.run(**kwargs)
        try:
            next(iterator)
            with self.assertRaises(TransportBusy) as ctx:
                list(self.transport.run(**self.run_kwargs("echo")))
            self.assertEqual(ctx.exception.status_code, 429)
            with self.assertRaises(TransportError) as ctx:
                list(self.transport.run(**dict(self.run_kwargs("echo"), run_id=kwargs["run_id"])))
            self.assertNotIsInstance(ctx.exception, TransportBusy)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn(kwargs["run_id"], str(ctx.exception))
        finally:
            self.fx.config.max_concurrency = original
            iterator.close()

    def test_connection_failure(self):
        import socket

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        transport = RemoteHttpTransport(f"http://127.0.0.1:{port}", TOKEN, connect_timeout=2)
        with self.assertRaises(TransportError) as ctx:
            list(transport.run(**self.run_kwargs("echo")))
        self.assertIsNone(ctx.exception.status_code)
        with self.assertRaises(TransportError):
            transport.cancel("x")

    def test_ignores_proxy_environment(self):
        saved = {key: os.environ.get(key) for key in ("HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")}
        os.environ["HTTP_PROXY"] = os.environ["http_proxy"] = "http://127.0.0.1:9"
        os.environ.pop("NO_PROXY", None)
        os.environ.pop("no_proxy", None)
        try:
            events = list(self.transport.run(**self.run_kwargs("echo")))
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(events[-1]["return_code"], 0)

    def test_cancel(self):
        kwargs = self.run_kwargs("sleep", timeout=60)
        events = []
        ready = threading.Event()

        def consume():
            for event in self.transport.run(**kwargs):
                events.append(event)
                if child_pid(event):
                    ready.set()

        thread = threading.Thread(target=consume)
        thread.start()
        self.assertTrue(ready.wait(10))
        self.assertTrue(self.transport.cancel(kwargs["run_id"]))
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertTrue(events[-1]["cancelled"])
        self.assertTrue(wait_until(lambda: not pid_alive(helpers.first_stdout_json(events)["child"]), timeout=5))
        self.assertFalse(self.transport.cancel(kwargs["run_id"]))
        self.assertFalse(self.transport.cancel("never-ran"))

    def test_timeout(self):
        events = list(self.transport.run(**self.run_kwargs("sleep", timeout=1)))
        self.assertTrue(events[-1]["timed_out"])
        self.assertFalse(events[-1]["cancelled"])

    def test_closing_generator_kills_process_group(self):
        iterator = self.transport.run(**self.run_kwargs("sleep", timeout=60))
        pid = next(iterator)["pid"]
        child = child_pid(next(iterator))
        iterator.close()
        self.assertTrue(wait_until(lambda: not pid_alive(pid) and not pid_alive(child), timeout=10))

    def test_check(self):
        result = self.transport.check(argv=["stubcli", "version"], home=self.fx.sandbox.home("chk"), env={})
        self.assertEqual(result, {"ok": True, "return_code": 0, "stdout": "stub 1.0", "stderr": "", "error": ""})
        result = self.transport.check(argv=["missing-cli"], home=self.fx.sandbox.home("chk"), env={})
        self.assertFalse(result["ok"])
        self.assertIsNone(result["return_code"])
        with self.assertRaises(TransportError) as ctx:
            self.transport.check(argv=["sh"], home=self.fx.sandbox.home("chk"), env={})
        self.assertEqual(ctx.exception.status_code, 400)

    def test_health(self):
        self.assertEqual(self.transport.health()["status"], "ok")


class _FakeRunnerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "500"

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.server.mode == "500":
            body = json.dumps({"error": "boom"}).encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        lines = [b'{"type":"started","pid":1}\n', b'{"type":"stdout","line":"a"}\n']
        if self.server.mode == "garbage":
            lines.append(b"not json\n")
        for line in lines:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
        if self.server.mode == "truncated":
            self.wfile.write(b"0\r\n\r\n")
        self.close_connection = True


class FakeRunnerTests(unittest.TestCase):
    def start(self, mode):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeRunnerHandler)
        server.daemon_threads = True
        server.mode = mode
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return RemoteHttpTransport(f"http://127.0.0.1:{server.server_address[1]}", TOKEN)

    def kwargs(self):
        return {"run_id": "1", "argv": ["x"], "stdin": None, "cwd": "/w", "home": "/h", "env": {}, "timeout_seconds": 5}

    def test_5xx(self):
        transport = self.start("500")
        with self.assertRaises(TransportError) as ctx:
            list(transport.run(**self.kwargs()))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn("boom", str(ctx.exception))

    def test_stream_without_exit(self):
        transport = self.start("truncated")
        events = []
        with self.assertRaises(TransportError) as ctx:
            for event in transport.run(**self.kwargs()):
                events.append(event)
        self.assertIn("exit", str(ctx.exception))
        self.assertEqual([e["type"] for e in events], ["started", "stdout"])

    def test_garbage_line(self):
        transport = self.start("garbage")
        with self.assertRaises(TransportError):
            list(transport.run(**self.kwargs()))


@unittest.skipUnless(helpers.IS_POSIX, "LocalTransport 的进程组语义需要 POSIX")
class LocalTransportTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = helpers.Sandbox(prefix="tn-local-test-")
        self.addCleanup(self.sandbox.cleanup)
        self.transport = LocalTransport(path=self.sandbox.path, kill_grace_seconds=1.0)

    def tearDown(self):
        self.assertTrue(wait_until(lambda: not runners_local._active_runs, timeout=10))

    def kwargs(self, *args, run_id=None, stdin=None, env=None, timeout=30, home=None):
        return {
            "run_id": run_id or helpers.next_run_id("local"),
            "argv": ["stubcli", *args],
            "stdin": stdin,
            "cwd": self.sandbox.workspace(),
            "home": home or self.sandbox.home(),
            "env": env or {},
            "timeout_seconds": timeout,
        }

    def test_stdin_and_event_order(self):
        events = list(self.transport.run(**self.kwargs("echo", "6", stdin="多行\n输入")))
        self.assertEqual(events[0]["type"], "started")
        self.assertEqual(events[-1]["type"], "exit")
        self.assertEqual(events[-1]["return_code"], 6)
        self.assertFalse(events[-1]["timed_out"])
        self.assertFalse(events[-1]["cancelled"])
        self.assertEqual(events[-1]["stderr_tail"], "err-1")
        stdout = [e["line"] for e in events if e["type"] == "stdout"]
        self.assertEqual(json.loads(stdout[0]), {"stdin": "多行\n输入"})
        self.assertEqual(stdout[1:], ["line-1", "line-2"])

    def test_stdin_none(self):
        events = list(self.transport.run(**self.kwargs("echo", stdin=None)))
        self.assertEqual(helpers.first_stdout_json(events), {"stdin": ""})

    def test_env_blacklist(self):
        for key in ("PATH", "HOME", "LD_PRELOAD", "DYLD_X", "NODE_OPTIONS", "GIT_SSH_COMMAND", "lower", "9X"):
            with self.subTest(key=key):
                with self.assertRaises(TransportError) as ctx:
                    list(self.transport.run(**self.kwargs("echo", env={key: "1"})))
                self.assertEqual(ctx.exception.status_code, 400)
                with self.assertRaises(TransportError):
                    self.transport.check(argv=["stubcli", "version"], home=self.sandbox.home(), env={key: "1"})

    def test_env_built_from_blank(self):
        os.environ["TN_LOCAL_PARENT_SECRET"] = "leak"
        try:
            events = list(self.transport.run(**self.kwargs("env", env={"API_KEY_X": "v"})))
        finally:
            os.environ.pop("TN_LOCAL_PARENT_SECRET", None)
        info = helpers.first_stdout_json(events)
        env = info["env"]
        self.assertEqual(env["PATH"], self.sandbox.path)
        self.assertEqual(env["HOME"], self.sandbox.home())
        self.assertEqual(env["USER"], "agent")
        self.assertEqual(env["NO_COLOR"], "1")
        self.assertEqual(env["API_KEY_X"], "v")
        self.assertNotIn("TN_LOCAL_PARENT_SECRET", env)
        self.assertEqual(info["pgid"], info["pid"])
        self.assertEqual(info["sid"], info["pid"])
        self.assertEqual(oct(os.stat(self.sandbox.home()).st_mode & 0o777), oct(0o700))

    def test_timeout(self):
        started = time.monotonic()
        events = list(self.transport.run(**self.kwargs("sleep", timeout=1)))
        self.assertTrue(events[-1]["timed_out"])
        self.assertFalse(events[-1]["cancelled"])
        self.assertLess(time.monotonic() - started, 8)
        self.assertTrue(wait_until(lambda: not pid_alive(helpers.first_stdout_json(events)["child"]), timeout=5))

    def test_cancel(self):
        kwargs = self.kwargs("sleep", timeout=60)
        events = []
        ready = threading.Event()

        def consume():
            for event in self.transport.run(**kwargs):
                events.append(event)
                if child_pid(event):
                    ready.set()

        thread = threading.Thread(target=consume)
        thread.start()
        self.assertTrue(ready.wait(10))
        # 另一个实例也能取消（get_transport 每次都会新建实例）
        self.assertTrue(LocalTransport().cancel(kwargs["run_id"]))
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertTrue(events[-1]["cancelled"])
        self.assertTrue(wait_until(lambda: not pid_alive(helpers.first_stdout_json(events)["child"]), timeout=5))
        self.assertFalse(self.transport.cancel(kwargs["run_id"]))

    def test_sigkill_after_grace(self):
        kwargs = self.kwargs("ignore_term", timeout=60)
        iterator = self.transport.run(**kwargs)
        next(iterator)
        self.assertEqual(next(iterator)["line"], "ready")
        self.assertTrue(self.transport.cancel(kwargs["run_id"]))
        events = list(iterator)
        self.assertTrue(events[-1]["cancelled"])
        self.assertEqual(events[-1]["return_code"], -9)

    def test_concurrency_limit(self):
        first = self.transport.run(**self.kwargs("sleep", timeout=60))
        second = self.transport.run(**self.kwargs("sleep", timeout=60))
        try:
            next(first)
            next(second)
            with self.assertRaises(TransportBusy):
                next(self.transport.run(**self.kwargs("echo")))
        finally:
            first.close()
            second.close()
        events = list(self.transport.run(**self.kwargs("echo")))
        self.assertEqual(events[-1]["return_code"], 0)

    def test_duplicate_run_id(self):
        kwargs = self.kwargs("sleep", timeout=60)
        first = self.transport.run(**kwargs)
        try:
            next(first)
            with self.assertRaises(TransportError) as ctx:
                next(self.transport.run(**dict(self.kwargs("echo"), run_id=kwargs["run_id"])))
            self.assertNotIsInstance(ctx.exception, TransportBusy)
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            first.close()

    def test_closing_generator_kills_process_group(self):
        iterator = self.transport.run(**self.kwargs("sleep", timeout=60))
        pid = next(iterator)["pid"]
        child = child_pid(next(iterator))
        iterator.close()
        self.assertTrue(wait_until(lambda: not pid_alive(pid) and not pid_alive(child), timeout=10))

    def test_missing_executable(self):
        transport = LocalTransport(path=self.sandbox.bin_dir)
        kwargs = self.kwargs("echo")
        kwargs["argv"] = ["definitely-not-installed"]
        with self.assertRaises(TransportError):
            list(transport.run(**kwargs))
        result = transport.check(argv=["definitely-not-installed"], home=self.sandbox.home(), env={})
        self.assertFalse(result["ok"])
        self.assertIsNone(result["return_code"])

    def test_allowed_executables(self):
        transport = LocalTransport(path=self.sandbox.path, allowed_executables=["other"])
        with self.assertRaises(TransportError):
            list(transport.run(**self.kwargs("echo")))

    def test_check(self):
        result = self.transport.check(argv=["stubcli", "version"], home=self.sandbox.home("chk"), env={})
        self.assertEqual(result, {"ok": True, "return_code": 0, "stdout": "stub 1.0", "stderr": "", "error": ""})
        result = self.transport.check(argv=["stubcli", "sleep"], home=self.sandbox.home("chk"), env={}, timeout_seconds=1)
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])


GEVENT_SCRIPT = r'''
from gevent import monkey
monkey.patch_all()

import json, os, sys, time, types
import gevent

backend_dir, bin_dir, base = sys.argv[1], sys.argv[2], sys.argv[3]
package = types.ModuleType("tasknexus_ai")
package.__path__ = [os.path.join(backend_dir, "tasknexus_ai")]
sys.modules["tasknexus_ai"] = package
from tasknexus_ai.runners import LocalTransport

transport = LocalTransport(path=bin_dir + ":/usr/local/bin:/usr/bin:/bin", kill_grace_seconds=1.0)
common = {"cwd": os.path.join(base, "ws"), "home": os.path.join(base, "home"), "env": {}}

ticks = []
def ticker():
    while True:
        ticks.append(time.monotonic())
        gevent.sleep(0.05)
tick = gevent.spawn(ticker)

events = list(transport.run(run_id="g1", argv=["stubcli", "echo"], stdin="gevent-stdin", timeout_seconds=20, **common))
stdout = [e["line"] for e in events if e["type"] == "stdout"]
assert json.loads(stdout[0]) == {"stdin": "gevent-stdin"}, events
assert events[-1]["type"] == "exit" and events[-1]["return_code"] == 0, events

start = time.monotonic()
events = list(transport.run(run_id="g2", argv=["stubcli", "sleep"], stdin=None, timeout_seconds=1, **common))
assert events[-1]["timed_out"] is True, events
elapsed = time.monotonic() - start
assert elapsed < 8, elapsed

def cancel_later():
    gevent.sleep(0.8)
    assert transport.cancel("g3")
gevent.spawn(cancel_later)
count_before = len(ticks)
events = list(transport.run(run_id="g3", argv=["stubcli", "sleep"], stdin=None, timeout_seconds=30, **common))
assert events[-1]["cancelled"] is True, events
# 运行期间其它协程仍在调度：说明没有阻塞 hub
assert len(ticks) - count_before >= 10, len(ticks) - count_before

result = transport.check(argv=["stubcli", "version"], home=common["home"], env={})
assert result["ok"] and result["stdout"] == "stub 1.0", result
tick.kill()
print("GEVENT-OK")
'''


@unittest.skipUnless(helpers.IS_POSIX and HAS_GEVENT, "需要 POSIX 且已安装 gevent")
class LocalTransportGeventTests(unittest.TestCase):
    def test_under_gevent_monkeypatch(self):
        sandbox = helpers.Sandbox(prefix="tn-gevent-test-")
        self.addCleanup(sandbox.cleanup)
        os.makedirs(os.path.join(sandbox.base, "ws"), exist_ok=True)
        result = subprocess.run(
            [sys.executable, "-c", GEVENT_SCRIPT, helpers.BACKEND_DIR, sandbox.bin_dir, sandbox.base],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("GEVENT-OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
