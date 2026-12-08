"""Runner 测试的公共工具：临时白名单目录、stub CLI、进程内启动 server.py、HTTP 辅助函数。"""

from __future__ import annotations

import http.client
import itertools
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
RUNNER_DIR = os.path.dirname(TESTS_DIR)
PLUGIN_DIR = os.path.dirname(RUNNER_DIR)
BACKEND_DIR = os.path.join(PLUGIN_DIR, "backend")
SERVER_PATH = os.path.join(RUNNER_DIR, "server.py")
LANDLOCK_EXEC_PATH = os.path.join(RUNNER_DIR, "landlock_exec.py")

if RUNNER_DIR not in sys.path:
    sys.path.insert(0, RUNNER_DIR)

import server as runner_server  # noqa: E402

TOKEN = "test-token-0123456789abcdef"
IS_POSIX = os.name == "posix"
IS_ROOT = IS_POSIX and os.geteuid() == 0
AGENT_UID = 10001
AGENT_GID = 10001

STUB_SOURCE = r'''
import json
import os
import signal
import subprocess
import sys
import time


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "echo"
    if mode == "version":
        print("stub 1.0")
        return 0
    if mode == "echo":
        data = sys.stdin.read()
        print(json.dumps({"stdin": data}, ensure_ascii=False))
        print("line-1")
        print("line-2")
        sys.stdout.flush()
        sys.stderr.write("err-1\n")
        sys.stderr.flush()
        return int(sys.argv[2]) if len(sys.argv) > 2 else 0
    if mode == "env":
        print(json.dumps({
            "env": dict(os.environ),
            "uid": os.getuid(),
            "gid": os.getgid(),
            "groups": os.getgroups(),
            "cwd": os.getcwd(),
            "pid": os.getpid(),
            "pgid": os.getpgid(0),
            "sid": os.getsid(0),
        }))
        return 0
    if mode == "sleep":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        print(json.dumps({"child": child.pid}), flush=True)
        time.sleep(120)
        return 0
    if mode == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("ready", flush=True)
        time.sleep(120)
        return 0
    if mode == "bigline":
        sys.stdout.write("x" * int(sys.argv[2]) + "\n")
        sys.stdout.write("after\n")
        sys.stdout.flush()
        return 0
    if mode == "stderr_flood":
        for index in range(2000):
            sys.stderr.write("e%05d-%s\n" % (index, "y" * 20))
        sys.stderr.write("LAST-LINE\n")
        return 3
    if mode == "read_file":
        target = sys.argv[2]
        try:
            with open(target, "r", encoding="utf-8") as handle:
                print(json.dumps({"ok": True, "content": handle.read()}))
        except OSError as exc:
            print(json.dumps({"ok": False, "errno": exc.errno, "error": str(exc)}))
        return 0
    if mode == "write_file":
        target = sys.argv[2]
        content = sys.argv[3]
        try:
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(content)
            print(json.dumps({"ok": True}))
        except OSError as exc:
            print(json.dumps({"ok": False, "errno": exc.errno, "error": str(exc)}))
        return 0
    if mode == "exit":
        return int(sys.argv[2])
    return 99


sys.exit(main())
'''

_ids = itertools.count(1)


def next_run_id(prefix: str = "run") -> str:
    return f"{prefix}-{os.getpid()}-{next(_ids)}"


def write_stub(directory: str, name: str = "stubcli") -> str:
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(f"#!{sys.executable}\n")
        handle.write(STUB_SOURCE)
    os.chmod(path, 0o755)
    return path


def make_dir(path: str, mode: int = 0o755) -> str:
    os.makedirs(path, exist_ok=True)
    os.chmod(path, mode)
    return path


class Sandbox:
    """临时目录：bin（stub CLI）、home 根、workspaces 根。"""

    def __init__(self, prefix: str = "tn-runner-test-"):
        self.base = make_dir(tempfile.mkdtemp(prefix=prefix))
        self.bin_dir = make_dir(os.path.join(self.base, "bin"))
        self.home_root = make_dir(os.path.join(self.base, "home"))
        self.ws_root = make_dir(os.path.join(self.base, "workspaces"))
        self.outside = make_dir(os.path.join(self.base, "outside"))
        self.stub_path = write_stub(self.bin_dir)
        self.path = f"{self.bin_dir}:/usr/local/bin:/usr/bin:/bin"

    def home(self, name: str = "agent-a") -> str:
        return os.path.join(self.home_root, name)

    def workspace(self, name: str = "p1") -> str:
        return os.path.join(self.ws_root, name)

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


class RunnerFixture:
    """在当前进程的线程里启动 server.py。"""

    def __init__(self, switch_user=None, **overrides):
        self.sandbox = Sandbox()
        options = {
            "token": TOKEN,
            "host": "127.0.0.1",
            "port": 0,
            "allowed_executables": ("stubcli", self.sandbox.stub_path, "missing-cli"),
            "allowed_workdirs": (self.sandbox.ws_root,),
            "allowed_homes": (self.sandbox.home_root,),
            "path": self.sandbox.path,
            "kill_grace_seconds": 1.0,
        }
        options.update(overrides)
        self.config = runner_server.RunnerConfig(**options)
        self.server = runner_server.create_server(self.config, switch_user=switch_user)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    @property
    def expected_uid(self) -> int:
        return self.server.run_as[0] if self.server.run_as else os.getuid()

    @property
    def expected_gid(self) -> int:
        return self.server.run_as[1] if self.server.run_as else os.getgid()

    def payload(self, args, *, run_id=None, stdin=None, env=None, timeout=30, cwd=None, home=None, argv0="stubcli"):
        return {
            "run_id": run_id or next_run_id(),
            "argv": [argv0, *args],
            "stdin": stdin,
            "cwd": cwd or self.sandbox.workspace(),
            "home": home or self.sandbox.home(),
            "env": env or {},
            "timeout_seconds": timeout,
        }

    def stop(self) -> None:
        self.server.registry.close_and_stop_all()
        wait_until(lambda: self.server.registry.active_count() == 0, timeout=10)
        self.server.shutdown()
        self.server.server_close()
        self.sandbox.cleanup()


def http_request(port, method, path, payload=None, *, token=TOKEN, raw_body=None, timeout=60):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        body = raw_body
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        return response.status, response.getheader("Content-Type") or "", data
    finally:
        conn.close()


def parse_ndjson(data: bytes) -> list:
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]


def run_events(port, payload, **kwargs):
    status, content_type, data = http_request(port, "POST", "/run", payload, **kwargs)
    if status == 200:
        return status, content_type, parse_ndjson(data)
    return status, content_type, json.loads(data.decode("utf-8"))


class StreamingRun:
    """保持 /run 连接，逐个读取事件。"""

    def __init__(self, port, payload, *, token=TOKEN, timeout=60):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        self.conn.request(
            "POST",
            "/run",
            body=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        self.response = self.conn.getresponse()
        self.status = self.response.status
        self.events: list = []

    def next_event(self):
        line = self.response.readline()
        if not line:
            return None
        event = json.loads(line)
        self.events.append(event)
        return event

    def read_until(self, predicate):
        while True:
            event = self.next_event()
            if event is None:
                raise AssertionError(f"连接在满足条件前结束：{self.events}")
            if predicate(event):
                return event

    def read_all(self) -> list:
        while self.next_event() is not None:
            pass
        return self.events

    def close(self) -> None:
        self.response.close()
        self.conn.close()


def stdout_json(event):
    if event.get("type") != "stdout":
        return None
    try:
        return json.loads(event["line"])
    except ValueError:
        return None


def first_stdout_json(events):
    """第一个能解析为 JSON 的 stdout 事件（stdout 与 stderr 来自不同管道，相对顺序不确定）。"""
    for event in events:
        data = stdout_json(event)
        if data is not None:
            return data
    raise AssertionError(f"没有 JSON 格式的 stdout：{events}")


def pid_alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
            data = handle.read()
    except FileNotFoundError:
        return False
    except OSError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    state = data.rsplit(")", 1)[-1].split()[0]
    return state not in ("Z", "X")


def wait_until(predicate, timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def import_runners():
    """导入 backend/tasknexus_ai/runners，不执行 tasknexus_ai/__init__.py（避免依赖宿主）。"""
    if "tasknexus_ai" not in sys.modules:
        package = types.ModuleType("tasknexus_ai")
        package.__path__ = [os.path.join(BACKEND_DIR, "tasknexus_ai")]
        sys.modules["tasknexus_ai"] = package
    import tasknexus_ai.runners as runners

    return runners
