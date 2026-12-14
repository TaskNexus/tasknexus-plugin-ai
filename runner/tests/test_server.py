"""runner/server.py 的单元测试（标准库 unittest，需要 POSIX）。

运行：python -m unittest discover -s runner/tests -v
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import helpers
from helpers import TOKEN, http_request, pid_alive, run_events, runner_server, stdout_json, wait_until

if not helpers.IS_POSIX:
    raise unittest.SkipTest("Runner 只支持 POSIX")


class RunnerServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = helpers.RunnerFixture()
        cls.port = cls.fx.port

    @classmethod
    def tearDownClass(cls):
        cls.fx.stop()

    def payload(self, *args, **kwargs):
        return self.fx.payload(list(args), **kwargs)

    def assert_error(self, status, data, expected_status, fragment=None):
        self.assertEqual(status, expected_status, data)
        self.assertIsInstance(data, dict)
        self.assertIn("error", data)
        if fragment:
            self.assertIn(fragment, data["error"])


class AuthTests(RunnerServerTestCase):
    def test_all_endpoints_require_token(self):
        cases = [
            ("GET", "/health", None),
            ("POST", "/run", self.payload("echo")),
            ("POST", "/check", {"argv": ["stubcli", "version"], "home": self.fx.sandbox.home()}),
            ("POST", "/runs/x/cancel", {}),
            ("GET", "/no-such-path", None),
        ]
        for method, path, body in cases:
            for token in (None, "wrong-token", ""):
                with self.subTest(path=path, token=token):
                    status, _, data = http_request(self.port, method, path, body, token=token)
                    self.assertEqual(status, 401)
                    self.assertIn("error", json.loads(data))

    def test_basic_scheme_rejected(self):
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/health", headers={"Authorization": f"Basic {TOKEN}"})
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, 401)
            self.assertEqual(response.getheader("WWW-Authenticate"), "Bearer")
        finally:
            conn.close()

    def test_health(self):
        status, content_type, data = http_request(self.port, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        body = json.loads(data)
        self.assertEqual(body, {"status": "ok", "version": "2.0.0", "active_runs": 0, "max_concurrency": 4})

    def test_unknown_path_and_method(self):
        status, _, data = http_request(self.port, "GET", "/nope")
        self.assertEqual(status, 404)
        status, _, data = http_request(self.port, "GET", "/run")
        self.assertEqual(status, 405)


class ConfigTests(unittest.TestCase):
    def test_defaults_match_contract(self):
        config = runner_server.load_config({"RUNNER_TOKEN": "abc"})
        self.assertEqual((config.host, config.port), ("0.0.0.0", 8790))
        self.assertEqual(
            config.allowed_executables,
            ("claude", "codex", "gemini", "cursor-agent", "kiro-cli", "codebuddy", "dsh", "agy"),
        )
        self.assertEqual(config.allowed_workdirs, ("/data/workspaces",))
        self.assertEqual(config.allowed_homes, ("/data/home",))
        self.assertEqual(config.max_concurrency, 4)
        self.assertEqual(config.max_timeout_seconds, 7200)
        self.assertEqual((config.run_as_uid, config.run_as_gid), (10001, 10001))
        self.assertEqual(config.path, "/usr/local/bin:/usr/bin:/bin")
        self.assertEqual(config.kill_grace_seconds, 5.0)
        self.assertEqual(config.max_line_bytes, 4 * 1024 * 1024)
        self.assertTrue(config.enable_path_isolation)
        self.assertEqual(config.landlock_ro_paths, ())
        self.assertEqual(config.landlock_rw_paths, ())

    def test_env_overrides(self):
        config = runner_server.load_config(
            {
                "RUNNER_TOKEN": "abc",
                "RUNNER_BIND": "127.0.0.1:9000",
                "RUNNER_ALLOWED_EXECUTABLES": "claude, /opt/bin/x ,",
                "RUNNER_MAX_CONCURRENCY": "2",
                "RUNNER_ENABLE_PATH_ISOLATION": "false",
                "RUNNER_LANDLOCK_RO_PATHS": "/opt/tools, /srv/ro",
                "RUNNER_LANDLOCK_RW_PATHS": "/srv/rw",
            }
        )
        self.assertEqual((config.host, config.port), ("127.0.0.1", 9000))
        self.assertEqual(config.allowed_executables, ("claude", "/opt/bin/x"))
        self.assertEqual(config.max_concurrency, 2)
        self.assertFalse(config.enable_path_isolation)
        self.assertEqual(config.landlock_ro_paths, ("/opt/tools", "/srv/ro"))
        self.assertEqual(config.landlock_rw_paths, ("/srv/rw",))

    def test_empty_token_refused(self):
        for environ in ({}, {"RUNNER_TOKEN": ""}, {"RUNNER_TOKEN": "   "}):
            with self.assertRaises(ValueError):
                runner_server.load_config(environ)
        with self.assertRaises(ValueError):
            runner_server.create_server(runner_server.RunnerConfig(token="", host="127.0.0.1", port=0))

    def test_root_run_as_refused(self):
        with self.assertRaises(ValueError):
            runner_server.load_config({"RUNNER_TOKEN": "abc", "RUNNER_RUN_AS_UID": "0"})

    def test_process_exits_without_token(self):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RUNNER_TOKEN": "", "RUNNER_BIND": "127.0.0.1:0"}
        result = subprocess.run(
            [sys.executable, helpers.SERVER_PATH], env=env, capture_output=True, text=True, timeout=30
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RUNNER_TOKEN", result.stderr)


class ValidationTests(RunnerServerTestCase):
    def test_executable_whitelist(self):
        cases = [
            ["/bin/sh", "-c", "id"],
            ["sh", "-c", "id"],
            ["./stubcli", "echo"],
            ["bin/stubcli", "echo"],
            [os.path.join(self.fx.sandbox.bin_dir, "..", "bin", "other")],
            ["missing-cli"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                payload = self.payload()
                payload["argv"] = argv
                status, _, data = run_events(self.port, payload)
                self.assert_error(status, data, 400)

    def test_absolute_path_in_whitelist_allowed(self):
        payload = self.payload("echo", argv0=self.fx.sandbox.stub_path)
        status, _, events = run_events(self.port, payload)
        self.assertEqual(status, 200, events)
        self.assertEqual(events[-1]["return_code"], 0)

    def test_name_absolute_path_not_listed_rejected(self):
        # 白名单只有 missing-cli 的名字，没有 /usr/bin/env 的绝对路径
        payload = self.payload("echo", argv0="/usr/bin/env")
        status, _, data = run_events(self.port, payload)
        self.assert_error(status, data, 400, "白名单")

    def test_cwd_whitelist(self):
        sandbox = self.fx.sandbox
        link = os.path.join(sandbox.ws_root, "escape-link")
        if not os.path.islink(link):
            os.symlink(sandbox.outside, link)
        cases = [
            "/etc",
            "relative/path",
            os.path.join(sandbox.ws_root, "..", "outside"),
            link,
            os.path.join(link, "sub"),
            sandbox.ws_root + "-sibling",
            "",
        ]
        for cwd in cases:
            with self.subTest(cwd=cwd):
                payload = self.payload("echo")
                payload["cwd"] = cwd
                status, _, data = run_events(self.port, payload)
                self.assert_error(status, data, 400)
        self.assertFalse(os.path.exists(os.path.join(sandbox.outside, "sub")))

    def test_home_whitelist(self):
        sandbox = self.fx.sandbox
        for home in ("/root", sandbox.home_root, os.path.join(sandbox.home_root, "..", "outside", "h"), "x"):
            with self.subTest(home=home):
                payload = self.payload("echo")
                payload["home"] = home
                status, _, data = run_events(self.port, payload)
                self.assert_error(status, data, 400)

    def test_cwd_equal_to_root_allowed(self):
        status, _, events = run_events(self.port, self.payload("echo", cwd=self.fx.sandbox.ws_root))
        self.assertEqual(status, 200, events)

    def test_env_blacklist(self):
        bad_keys = [
            "PATH",
            "HOME",
            "USER",
            "LOGNAME",
            "SHELL",
            "TMPDIR",
            "TMP",
            "TEMP",
            "NODE_OPTIONS",
            "NODE_PATH",
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONSTARTUP",
            "BASH_ENV",
            "ENV",
            "PROMPT_COMMAND",
            "IFS",
            "GIT_SSH_COMMAND",
            "_TN_LANDLOCK_CONFIG",
            "LD_PRELOAD",
            "LD_LIBRARY_PATH",
            "DYLD_INSERT_LIBRARIES",
            "lower_case",
            "1ABC",
            "A-B",
            "A B",
            "FOO\n",
            "",
        ]
        for key in bad_keys:
            with self.subTest(key=key):
                status, _, data = run_events(self.port, self.payload("echo", env={key: "x"}))
                self.assert_error(status, data, 400)
        status, _, data = run_events(self.port, self.payload("echo", env={"GOOD_KEY": 1}))
        self.assert_error(status, data, 400)

    def test_bad_requests(self):
        for patch in ({"run_id": ""}, {"run_id": "a/b"}, {"run_id": None}, {"argv": []}, {"argv": "stubcli"},
                      {"argv": ["stubcli", 1]}, {"stdin": 1}, {"timeout_seconds": 0}, {"timeout_seconds": "10"},
                      {"timeout_seconds": True}, {"env": []}):
            with self.subTest(patch=patch):
                payload = self.payload("echo")
                payload.update(patch)
                status, _, data = run_events(self.port, payload)
                self.assert_error(status, data, 400)
        status, _, data = http_request(self.port, "POST", "/run", raw_body=b"{not json")
        self.assertEqual(status, 400)
        status, _, data = http_request(self.port, "POST", "/run", raw_body=b"[1, 2]")
        self.assertEqual(status, 400)

    def test_no_directory_created_for_rejected_request(self):
        home = self.fx.sandbox.home("never-created")
        payload = self.payload("echo", home=home, env={"LD_PRELOAD": "x"})
        status, _, _ = run_events(self.port, payload)
        self.assertEqual(status, 400)
        self.assertFalse(os.path.exists(home))


class RunTests(RunnerServerTestCase):
    def test_ndjson_order_and_exit_last(self):
        status, content_type, events = run_events(self.port, self.payload("echo", "7", stdin="hi"))
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/x-ndjson")
        self.assertEqual(events[0]["type"], "started")
        self.assertIsInstance(events[0]["pid"], int)
        self.assertEqual(events[-1]["type"], "exit")
        self.assertEqual([e["type"] for e in events].count("exit"), 1)
        for event in events[1:-1]:
            self.assertIn(event["type"], ("stdout", "stderr"))
        stdout = [e["line"] for e in events if e["type"] == "stdout"]
        self.assertEqual(stdout, [json.dumps({"stdin": "hi"}), "line-1", "line-2"])
        self.assertIn({"type": "stderr", "line": "err-1"}, events)
        exit_event = events[-1]
        self.assertEqual(exit_event["return_code"], 7)
        self.assertFalse(exit_event["timed_out"])
        self.assertFalse(exit_event["cancelled"])
        self.assertEqual(exit_event["stderr_tail"], "err-1")

    def test_stdin_written_and_closed(self):
        text = "你好，Runner\n第二行 -- --flag\n" + "z" * 200000
        status, _, events = run_events(self.port, self.payload("echo", stdin=text))
        self.assertEqual(status, 200)
        self.assertEqual(helpers.first_stdout_json(events), {"stdin": text})

    def test_stdin_none_is_empty(self):
        status, _, events = run_events(self.port, self.payload("echo", stdin=None))
        self.assertEqual(status, 200)
        self.assertEqual(helpers.first_stdout_json(events), {"stdin": ""})

    def test_env_built_from_blank(self):
        os.environ["TN_PARENT_SECRET"] = "should-not-leak"
        try:
            env = {"FOO_BAR": "baz", "LANG": "en_US.UTF-8", "ANTHROPIC_API_KEY": "sk-test"}
            status, _, events = run_events(self.port, self.payload("env", env=env))
        finally:
            os.environ.pop("TN_PARENT_SECRET", None)
        self.assertEqual(status, 200)
        info = helpers.first_stdout_json(events)
        child_env = info["env"]
        home = os.path.realpath(self.fx.sandbox.home())
        cwd = os.path.realpath(self.fx.sandbox.workspace())
        self.assertEqual(child_env["PATH"], self.fx.config.path)
        self.assertEqual(child_env["HOME"], home)
        self.assertEqual(child_env["USER"], "agent")
        self.assertEqual(child_env["LOGNAME"], "agent")
        self.assertEqual(child_env["TERM"], "dumb")
        self.assertEqual(child_env["NO_COLOR"], "1")
        self.assertEqual(child_env["SHELL"], "/bin/bash")
        self.assertEqual(child_env["TMPDIR"], cwd)
        self.assertEqual(child_env["TMP"], cwd)
        self.assertEqual(child_env["TEMP"], cwd)
        self.assertEqual(child_env["LANG"], "en_US.UTF-8")
        self.assertEqual(child_env["FOO_BAR"], "baz")
        self.assertEqual(child_env["ANTHROPIC_API_KEY"], "sk-test")
        self.assertNotIn("TN_PARENT_SECRET", child_env)
        self.assertNotIn("RUNNER_TOKEN", child_env)
        self.assertNotIn("_TN_LANDLOCK_CONFIG", child_env)
        allowed = {
            "PATH",
            "HOME",
            "USER",
            "LOGNAME",
            "SHELL",
            "TMPDIR",
            "TMP",
            "TEMP",
            "LANG",
            "TERM",
            "NO_COLOR",
            "FOO_BAR",
            "ANTHROPIC_API_KEY",
        }
        self.assertEqual(set(child_env) - allowed - {"LC_CTYPE"}, set())
        self.assertEqual(info["cwd"], cwd)
        # 新会话：pid == pgid == sid
        self.assertEqual(info["pid"], events[0]["pid"])
        self.assertEqual(info["pgid"], info["pid"])
        self.assertEqual(info["sid"], info["pid"])

    def test_runs_as_agent_user(self):
        status, _, events = run_events(self.port, self.payload("env"))
        self.assertEqual(status, 200)
        info = helpers.first_stdout_json(events)
        self.assertEqual(info["uid"], self.fx.expected_uid)
        self.assertEqual(info["gid"], self.fx.expected_gid)
        if helpers.IS_ROOT:
            self.assertEqual(info["uid"], helpers.AGENT_UID)
            self.assertNotIn(0, info["groups"])

    def test_home_and_cwd_created_with_owner(self):
        home = self.fx.sandbox.home("owner-check")
        cwd = os.path.join(self.fx.sandbox.ws_root, "nested", "project")
        status, _, events = run_events(self.port, self.payload("echo", home=home, cwd=cwd))
        self.assertEqual(status, 200, events)
        info = os.stat(home)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
        self.assertEqual(info.st_uid, self.fx.expected_uid)
        for path in (os.path.join(self.fx.sandbox.ws_root, "nested"), cwd):
            self.assertEqual(os.stat(path).st_uid, self.fx.expected_uid)
        # 权限被改宽后，下一次运行恢复为 700
        os.chmod(home, 0o755)
        run_events(self.port, self.payload("echo", home=home, cwd=cwd))
        self.assertEqual(stat.S_IMODE(os.stat(home).st_mode), 0o700)

    def test_long_stdout_line_truncated(self):
        limit = runner_server.MAX_LINE_BYTES
        status, _, events = run_events(self.port, self.payload("bigline", str(limit + 1024 * 1024)))
        self.assertEqual(status, 200)
        stdout = [e["line"] for e in events if e["type"] == "stdout"]
        self.assertEqual(len(stdout), 2)
        self.assertEqual(len(stdout[0]), limit)
        self.assertEqual(stdout[1], "after")
        self.assertEqual(events[-1]["return_code"], 0)

    def test_line_exactly_at_limit_kept(self):
        limit = runner_server.MAX_LINE_BYTES
        status, _, events = run_events(self.port, self.payload("bigline", str(limit)))
        stdout = [e["line"] for e in events if e["type"] == "stdout"]
        self.assertEqual([len(line) for line in stdout], [limit, 5])

    def test_stderr_tail_keeps_last_16k(self):
        status, _, events = run_events(self.port, self.payload("stderr_flood"))
        self.assertEqual(status, 200)
        exit_event = events[-1]
        self.assertEqual(exit_event["return_code"], 3)
        tail = exit_event["stderr_tail"]
        self.assertTrue(tail.endswith("LAST-LINE"))
        self.assertLessEqual(len(tail.encode("utf-8")), 16 * 1024)
        self.assertGreater(len(tail.encode("utf-8")), 16 * 1024 - 64)
        self.assertEqual(sum(1 for e in events if e["type"] == "stderr"), 2001)

    def test_logs_do_not_contain_env_values_or_stdin(self):
        payload = self.payload("echo", stdin="secret-prompt-456", env={"SECRET_KEY_X": "topsecret-value-123"})
        with self.assertLogs("tasknexus_runner", level="DEBUG") as captured:
            status, _, events = run_events(self.port, payload)
            # “已结束”日志在响应写完之后、释放登记之前输出
            self.assertTrue(wait_until(lambda: self.fx.server.registry.active_count() == 0, timeout=5))
        self.assertEqual(status, 200)
        text = "\n".join(captured.output)
        self.assertIn(f"run_id={payload['run_id']}", text)
        self.assertIn("argv0=stubcli", text)
        self.assertIn("return_code=0", text)
        self.assertNotIn("topsecret-value-123", text)
        self.assertNotIn("secret-prompt-456", text)


class TerminationTests(RunnerServerTestCase):
    def test_timeout_kills_process_group(self):
        started = time.monotonic()
        stream = helpers.StreamingRun(self.port, self.payload("sleep", timeout=1))
        try:
            self.assertEqual(stream.status, 200)
            child = stdout_json(stream.read_until(lambda e: stdout_json(e) is not None))["child"]
            events = stream.read_all()
        finally:
            stream.close()
        exit_event = events[-1]
        self.assertEqual(exit_event["type"], "exit")
        self.assertTrue(exit_event["timed_out"])
        self.assertFalse(exit_event["cancelled"])
        self.assertLess(time.monotonic() - started, 8)
        self.assertTrue(wait_until(lambda: not pid_alive(child), timeout=5), "孙进程没有被终止")

    def test_timeout_capped_by_max(self):
        original = self.fx.config.max_timeout_seconds
        self.fx.config.max_timeout_seconds = 1
        try:
            started = time.monotonic()
            status, _, events = run_events(self.port, self.payload("sleep", timeout=600))
        finally:
            self.fx.config.max_timeout_seconds = original
        self.assertEqual(status, 200)
        self.assertTrue(events[-1]["timed_out"])
        self.assertLess(time.monotonic() - started, 8)

    def test_cancel(self):
        run_id = helpers.next_run_id("cancel")
        stream = helpers.StreamingRun(self.port, self.payload("sleep", run_id=run_id, timeout=60))
        try:
            child = stdout_json(stream.read_until(lambda e: stdout_json(e) is not None))["child"]
            status, _, data = http_request(self.port, "POST", f"/runs/{run_id}/cancel", {})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(data), {"cancelled": True})
            events = stream.read_all()
        finally:
            stream.close()
        exit_event = events[-1]
        self.assertEqual(exit_event["type"], "exit")
        self.assertTrue(exit_event["cancelled"])
        self.assertFalse(exit_event["timed_out"])
        self.assertTrue(wait_until(lambda: not pid_alive(child), timeout=5))
        # 运行结束后再取消
        status, _, data = http_request(self.port, "POST", f"/runs/{run_id}/cancel", {})
        self.assertEqual(json.loads(data), {"cancelled": False})

    def test_cancel_unknown_run(self):
        status, _, data = http_request(self.port, "POST", "/runs/does-not-exist/cancel", {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {"cancelled": False})
        status, _, data = http_request(self.port, "POST", "/runs/does-not-exist/cancel", raw_body=None)
        self.assertEqual(status, 200)

    def test_sigkill_after_grace(self):
        run_id = helpers.next_run_id("stubborn")
        stream = helpers.StreamingRun(self.port, self.payload("ignore_term", run_id=run_id, timeout=60))
        try:
            stream.read_until(lambda e: e.get("line") == "ready")
            started = time.monotonic()
            http_request(self.port, "POST", f"/runs/{run_id}/cancel", {})
            events = stream.read_all()
        finally:
            stream.close()
        elapsed = time.monotonic() - started
        exit_event = events[-1]
        self.assertTrue(exit_event["cancelled"])
        self.assertEqual(exit_event["return_code"], -9)
        self.assertGreaterEqual(elapsed, self.fx.config.kill_grace_seconds - 0.2)
        self.assertLess(elapsed, self.fx.config.kill_grace_seconds + 4)

    def test_client_disconnect_kills_process_group(self):
        payload = self.payload("sleep", timeout=60)
        body = json.dumps(payload).encode("utf-8")
        request = (
            f"POST /run HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {TOKEN}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=30)
        received = b""
        try:
            sock.sendall(request)
            while b'\\"child\\"' not in received and b'"child"' not in received:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                received += chunk
        finally:
            sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        pid = int(re.search(rb'"pid":(\d+)', received).group(1))
        child = int(re.search(rb'child\\?"\s*:\s*(\d+)', received).group(1))
        self.assertTrue(wait_until(lambda: not pid_alive(pid) and not pid_alive(child), timeout=10), "断开后进程仍在运行")
        self.assertTrue(wait_until(lambda: self.fx.server.registry.active_count() == 0, timeout=5))


class ConcurrencyTests(RunnerServerTestCase):
    def test_concurrency_limit_429(self):
        original = self.fx.config.max_concurrency
        self.fx.config.max_concurrency = 1
        run_id = helpers.next_run_id("busy")
        stream = helpers.StreamingRun(self.port, self.payload("sleep", run_id=run_id, timeout=60))
        try:
            stream.read_until(lambda e: stdout_json(e) is not None)
            status, _, data = http_request(self.port, "GET", "/health")
            self.assertEqual(json.loads(data)["active_runs"], 1)
            status, _, data = run_events(self.port, self.payload("echo"))
            self.assert_error(status, data, 429)
            # 同一个 run_id 优先返回 409
            status, _, data = run_events(self.port, self.payload("echo", run_id=run_id))
            self.assert_error(status, data, 409)
        finally:
            self.fx.config.max_concurrency = original
            http_request(self.port, "POST", f"/runs/{run_id}/cancel", {})
            stream.read_all()
            stream.close()
        self.assertTrue(wait_until(lambda: self.fx.server.registry.active_count() == 0, timeout=5))
        status, _, events = run_events(self.port, self.payload("echo"))
        self.assertEqual(status, 200)

    def test_duplicate_run_id_409(self):
        run_id = helpers.next_run_id("dup")
        stream = helpers.StreamingRun(self.port, self.payload("sleep", run_id=run_id, timeout=60))
        try:
            stream.read_until(lambda e: stdout_json(e) is not None)
            status, _, data = run_events(self.port, self.payload("echo", run_id=run_id))
            self.assert_error(status, data, 409, run_id)
        finally:
            http_request(self.port, "POST", f"/runs/{run_id}/cancel", {})
            stream.read_all()
            stream.close()

    def setUp(self):
        self.assertTrue(wait_until(lambda: self.fx.server.registry.active_count() == 0, timeout=10))

    def test_parallel_runs(self):
        results = []

        def worker():
            results.append(run_events(self.port, self.payload("echo", stdin="p")))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(status for status, _, _ in results), [200, 200, 200, 200])


class CheckTests(RunnerServerTestCase):
    def test_check_ok(self):
        status, _, data = http_request(
            self.port, "POST", "/check", {"argv": ["stubcli", "version"], "home": self.fx.sandbox.home("chk"), "env": {}}
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(data), {"ok": True, "return_code": 0, "stdout": "stub 1.0", "stderr": "", "error": ""}
        )
        self.assertEqual(stat.S_IMODE(os.stat(self.fx.sandbox.home("chk")).st_mode), 0o700)

    def test_check_nonzero_exit(self):
        status, _, data = http_request(
            self.port, "POST", "/check", {"argv": ["stubcli", "exit", "5"], "home": self.fx.sandbox.home("chk")}
        )
        body = json.loads(data)
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["return_code"], 5)
        self.assertTrue(body["error"])

    def test_check_uses_home_as_cwd(self):
        home = self.fx.sandbox.home("chk-cwd")
        status, _, data = http_request(self.port, "POST", "/check", {"argv": ["stubcli", "env"], "home": home})
        info = json.loads(json.loads(data)["stdout"])
        self.assertEqual(info["cwd"], os.path.realpath(home))
        self.assertEqual(info["env"]["HOME"], os.path.realpath(home))

    def test_check_timeout(self):
        status, _, data = http_request(
            self.port,
            "POST",
            "/check",
            {"argv": ["stubcli", "sleep"], "home": self.fx.sandbox.home("chk"), "timeout_seconds": 1},
        )
        body = json.loads(data)
        self.assertFalse(body["ok"])
        self.assertIn("超时", body["error"])

    def test_check_missing_executable(self):
        status, _, data = http_request(
            self.port, "POST", "/check", {"argv": ["missing-cli", "--version"], "home": self.fx.sandbox.home("chk")}
        )
        body = json.loads(data)
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertIsNone(body["return_code"])
        self.assertIn("missing-cli", body["error"])

    def test_check_rejects_invalid(self):
        home = self.fx.sandbox.home("chk")
        for body in (
            {"argv": ["sh", "-c", "id"], "home": home},
            {"argv": ["stubcli", "version"], "home": "/etc"},
            {"argv": ["stubcli", "version"], "home": home, "env": {"LD_PRELOAD": "x"}},
        ):
            with self.subTest(body=body):
                status, _, data = http_request(self.port, "POST", "/check", body)
                self.assertEqual(status, 400)
                self.assertIn("error", json.loads(data))


class NoSwitchTests(unittest.TestCase):
    """switch_user=False 时（即服务非 root）CLI 以当前用户运行。"""

    def test_no_switch_runs_as_current_user(self):
        fx = helpers.RunnerFixture(switch_user=False)
        try:
            self.assertIsNone(fx.server.run_as)
            status, _, events = run_events(fx.port, fx.payload(["env"]))
            info = helpers.first_stdout_json(events)
            self.assertEqual(info["uid"], os.getuid())
            self.assertEqual(stat.S_IMODE(os.stat(fx.sandbox.home()).st_mode), 0o700)
        finally:
            fx.stop()

    @unittest.skipUnless(helpers.IS_ROOT, "需要 root 才能以 nobody 启动 Runner")
    def test_non_root_server_warns_and_does_not_switch(self):
        nobody = 65534
        base = tempfile.mkdtemp(prefix="tn-runner-nobody-")
        try:
            os.chmod(base, 0o755)
            sandbox_bin = helpers.make_dir(os.path.join(base, "bin"))
            stub = helpers.write_stub(sandbox_bin)
            runner_dir = helpers.make_dir(os.path.join(base, "runner"))
            server_copy = os.path.join(runner_dir, "server.py")
            landlock_copy = os.path.join(runner_dir, "landlock_exec.py")
            shutil.copy(helpers.SERVER_PATH, server_copy)
            shutil.copy(helpers.LANDLOCK_EXEC_PATH, landlock_copy)
            os.chmod(server_copy, 0o644)
            os.chmod(landlock_copy, 0o644)
            for name in ("home", "ws"):
                path = helpers.make_dir(os.path.join(base, name))
                os.chown(path, nobody, nobody)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            env = {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "RUNNER_TOKEN": TOKEN,
                "RUNNER_BIND": f"127.0.0.1:{port}",
                "RUNNER_ALLOWED_EXECUTABLES": stub,
                "RUNNER_ALLOWED_WORKDIRS": os.path.join(base, "ws"),
                "RUNNER_ALLOWED_HOMES": os.path.join(base, "home"),
            }
            proc = subprocess.Popen(
                [sys.executable, server_copy],
                env=env,
                user=nobody,
                group=nobody,
                extra_groups=[],
                cwd=base,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                def healthy():
                    try:
                        return http_request(port, "GET", "/health", timeout=2)[0] == 200
                    except OSError:
                        return False

                self.assertTrue(wait_until(healthy, timeout=15), "nobody 运行的 Runner 没有启动")
                payload = {
                    "run_id": "nobody-1",
                    "argv": [stub, "env"],
                    "stdin": None,
                    "cwd": os.path.join(base, "ws", "p"),
                    "home": os.path.join(base, "home", "a"),
                    "env": {},
                    "timeout_seconds": 20,
                }
                status, _, events = run_events(port, payload)
                self.assertEqual(status, 200, events)
                self.assertEqual(helpers.first_stdout_json(events)["uid"], nobody)
            finally:
                proc.terminate()
                _, stderr = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("未以 root 运行", stderr.decode("utf-8", "replace"))
        finally:
            shutil.rmtree(base, ignore_errors=True)


class LandlockIsolationTests(unittest.TestCase):
    def test_blocks_cross_agent_and_cross_project_access(self):
        fx = helpers.RunnerFixture(enable_path_isolation=True)
        try:
            other_home = fx.sandbox.home("agent-b")
            other_ws = fx.sandbox.workspace("p2")
            own_home = fx.sandbox.home("agent-a")
            own_ws = fx.sandbox.workspace("p1")
            os.makedirs(other_home, mode=0o700, exist_ok=True)
            os.makedirs(other_ws, mode=0o755, exist_ok=True)
            other_secret = os.path.join(other_home, "secret.txt")
            other_code = os.path.join(other_ws, "code.txt")
            with open(other_secret, "w", encoding="utf-8") as handle:
                handle.write("top-secret-agent-b")
            with open(other_code, "w", encoding="utf-8") as handle:
                handle.write("other-project-code")
            if fx.server.run_as is not None:
                uid, gid = fx.server.run_as
                os.chown(other_home, uid, gid)
                os.chown(other_secret, uid, gid)
                os.chown(other_ws, uid, gid)
                os.chown(other_code, uid, gid)

            own_home_file = os.path.join(own_home, "mine.txt")
            own_ws_file = os.path.join(own_ws, "work.txt")

            status, _, events = run_events(
                fx.port, fx.payload(["write_file", own_home_file, "ok-home"], home=own_home, cwd=own_ws)
            )
            self.assertEqual(status, 200, events)
            self.assertTrue(helpers.first_stdout_json(events)["ok"])

            status, _, events = run_events(
                fx.port, fx.payload(["write_file", own_ws_file, "ok-ws"], home=own_home, cwd=own_ws)
            )
            self.assertEqual(status, 200, events)
            self.assertTrue(helpers.first_stdout_json(events)["ok"])

            for forbidden_target in (other_secret, other_code, helpers.SERVER_PATH):
                with self.subTest(target=forbidden_target):
                    status, _, events = run_events(
                        fx.port, fx.payload(["read_file", forbidden_target], home=own_home, cwd=own_ws)
                    )
                    self.assertEqual(status, 200, events)
                    result = helpers.first_stdout_json(events)
                    self.assertFalse(result["ok"], f"Landlock 未拦截读取：{forbidden_target}")
        finally:
            fx.stop()

    def test_disabled_path_isolation_allows_explicit_opt_out(self):
        fx = helpers.RunnerFixture(enable_path_isolation=False)
        try:
            other_ws = fx.sandbox.workspace("p2")
            os.makedirs(other_ws, mode=0o755, exist_ok=True)
            other_code = os.path.join(other_ws, "code.txt")
            with open(other_code, "w", encoding="utf-8") as handle:
                handle.write("visible-when-disabled")
            status, _, events = run_events(
                fx.port, fx.payload(["read_file", other_code], home=fx.sandbox.home("agent-a"), cwd=fx.sandbox.workspace("p1"))
            )
            self.assertEqual(status, 200, events)
            result = helpers.first_stdout_json(events)
            self.assertTrue(result["ok"])
            self.assertEqual(result["content"], "visible-when-disabled")
        finally:
            fx.stop()

    def test_temp_files_created_readable_and_cleaned_up(self):
        fx = helpers.RunnerFixture(enable_path_isolation=True)
        try:
            own_home = fx.sandbox.home("agent-a")
            own_ws = fx.sandbox.workspace("p1")
            run_id = helpers.next_run_id("mcp")
            target = os.path.join(own_ws, ".tn_runtime", run_id, "mcp.json")
            payload = fx.payload(
                ["read_file", target],
                run_id=run_id,
                home=own_home,
                cwd=own_ws,
            )
            payload["temp_files"] = [
                {"rel_path": "mcp.json", "content": '{"mcpServers":{"gat":{"url":"http://backend:8000"}}}', "mode": "0600"}
            ]
            with self.assertLogs("tasknexus_runner", level="DEBUG") as captured:
                status, _, events = run_events(fx.port, payload)
                self.assertTrue(wait_until(lambda: fx.server.registry.active_count() == 0, timeout=5))
            self.assertEqual(status, 200, events)
            result = helpers.first_stdout_json(events)
            self.assertTrue(result["ok"], result)
            self.assertIn("http://backend:8000", result["content"])
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(os.path.join(own_ws, ".tn_runtime")))
            self.assertNotIn("http://backend:8000", "\n".join(captured.output))

            for bad_rel in ("/etc/passwd", "../escape.json", "sub/../x.json", "", "a\\b.json"):
                bad_payload = fx.payload(["echo"], home=own_home, cwd=own_ws)
                bad_payload["temp_files"] = [{"rel_path": bad_rel, "content": "x"}]
                status, _, _ = run_events(fx.port, bad_payload)
                self.assertEqual(status, 400)
        finally:
            fx.stop()


class AuthSessionTests(RunnerServerTestCase):
    def test_auth_endpoints_require_token(self):
        for method, path, body in (
            ("POST", "/auth/sessions", {"session_id": "s1", "argv": ["stubcli", "version"], "home": self.fx.sandbox.home()}),
            ("GET", "/auth/sessions/s1", None),
            ("POST", "/auth/sessions/s1/input", {"data": "abc\n"}),
            ("POST", "/auth/sessions/s1/cancel", {}),
        ):
            status, _, _ = http_request(self.port, method, path, body, token="bad-token")
            self.assertEqual(status, 401)

    def test_auth_session_rejects_browser_env(self):
        status, _, data = http_request(
            self.port,
            "POST",
            "/auth/sessions",
            {
                "session_id": helpers.next_run_id("auth-bad"),
                "argv": ["stubcli", "version"],
                "home": self.fx.sandbox.home("auth-bad"),
                "env": {"BROWSER": "/bin/sh"},
            },
        )
        self.assert_error(status, json.loads(data), 400, "BROWSER")

    def test_auth_session_lifecycle_pty_and_input(self):
        session_id = helpers.next_run_id("auth-pty")
        home = self.fx.sandbox.home("auth-pty")
        status, _, data = http_request(
            self.port,
            "POST",
            "/auth/sessions",
            {
                "session_id": session_id,
                "argv": ["stubcli", "echo"],
                "home": home,
                "env": {},
                "timeout_seconds": 30,
                "use_pty": True,
            },
        )
        self.assertEqual(status, 200, data)
        body = json.loads(data)
        self.assertEqual(body["status"], "running")

        conflict_status, _, _ = http_request(
            self.port,
            "POST",
            "/auth/sessions",
            {
                "session_id": helpers.next_run_id("auth-dup"),
                "argv": ["stubcli", "sleep"],
                "home": home,
                "env": {},
            },
        )
        self.assertEqual(conflict_status, 409)

        input_status, _, _ = http_request(
            self.port,
            "POST",
            f"/auth/sessions/{session_id}/input",
            {"data": "code-123\n\x04"},
        )
        self.assertEqual(input_status, 200)

        collected = ""
        offset = 0
        final = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            poll_status, _, poll_data = http_request(self.port, "GET", f"/auth/sessions/{session_id}?offset={offset}")
            self.assertEqual(poll_status, 200, poll_data)
            snap = json.loads(poll_data)
            collected += snap["output_chunk"]
            offset = snap["next_offset"]
            if snap["status"] != "running":
                final = snap
                break
            time.sleep(0.1)
        self.assertIsNotNone(final)
        self.assertEqual(final["status"], "succeeded", collected)
        self.assertIn("code-123", collected)

    def test_auth_session_cancel(self):
        session_id = helpers.next_run_id("auth-cancel")
        status, _, data = http_request(
            self.port,
            "POST",
            "/auth/sessions",
            {
                "session_id": session_id,
                "argv": ["stubcli", "sleep"],
                "home": self.fx.sandbox.home("auth-cancel"),
                "env": {},
                "use_pty": True,
            },
        )
        self.assertEqual(status, 200, data)
        cancel_status, _, cancel_data = http_request(self.port, "POST", f"/auth/sessions/{session_id}/cancel", {})
        self.assertEqual(cancel_status, 200)
        self.assertTrue(json.loads(cancel_data)["cancelled"])
        self.assertTrue(
            wait_until(
                lambda: json.loads(http_request(self.port, "GET", f"/auth/sessions/{session_id}")[2])["status"] == "cancelled",
                timeout=8,
            )
        )


if __name__ == "__main__":
    unittest.main()
