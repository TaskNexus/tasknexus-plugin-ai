"""LocalTransport：在当前进程用 subprocess 执行 CLI，仅供本机开发调试。

语义与 Runner 一致：prompt 走 stdin、独立进程组、超时与取消时先 SIGTERM 再 SIGKILL、
环境变量从空白构造并拒绝危险键、全局并发上限 LOCAL_MAX_CONCURRENCY。
不切换用户，也不校验目录白名单。

gevent：所有阻塞操作（subprocess、管道读写、queue、time.sleep、threading）都在调用时
通过模块属性取得，monkeypatch 之后自动变成协作式实现；不使用 os.waitid 等未被 patch 的调用。
Windows：可以 import；运行时没有进程组，只终止 CLI 主进程。
"""

from __future__ import annotations

import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from typing import Iterator

from .base import (
    DEFAULT_CHECK_TIMEOUT_SECONDS,
    KILL_GRACE_SECONDS,
    MAX_LINE_BYTES,
    RUNTIME_TEMP_DIR_NAME,
    STDERR_TAIL_BYTES,
    Transport,
    TransportBusy,
    TransportError,
    check_result,
    validate_argv,
    validate_env,
    validate_temp_files,
)

LOCAL_MAX_CONCURRENCY = 2
DEFAULT_RUN_TIMEOUT_SECONDS = 7200
EXIT_DRAIN_SECONDS = 2.0
CHECK_OUTPUT_LIMIT = 64 * 1024
LOCAL_AUTH_MAX_CONCURRENCY = 4
LOCAL_AUTH_DEFAULT_TIMEOUT_SECONDS = 300
LOCAL_AUTH_MAX_TIMEOUT_SECONDS = 600
LOCAL_AUTH_RETENTION_SECONDS = 120.0
LOCAL_AUTH_MAX_OUTPUT_CHARS = 256 * 1024
LOCAL_AUTH_MAX_INPUT_BYTES = 4 * 1024

_POSIX = os.name == "posix"
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_WINDOWS_ENV_KEYS = ("SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR", "TEMP", "TMP")

_registry_lock = threading.Lock()
_active_runs: dict = {}
_auth_lock = threading.Lock()
_auth_sessions: dict = {}


def _read_line(stream, limit: int):
    """读取一行并去掉行尾换行。返回 bytes；EOF 返回 None。超长行截断到 limit 字节。"""
    chunk = stream.readline(limit + 1)
    if not chunk:
        return None
    if chunk.endswith(b"\n"):
        line = chunk[:-1]
    elif len(chunk) > limit:
        line = chunk[:limit]
        while True:
            rest = stream.readline(65536)
            if not rest or rest.endswith(b"\n"):
                break
    else:
        line = chunk
    if line.endswith(b"\r"):
        line = line[:-1]
    return line


class _LocalProcess:
    def __init__(self, *, argv, executable, cwd, env, stdin_text, kill_grace_seconds, max_line_bytes):
        self.argv = argv
        self.executable = executable
        self.cwd = cwd
        self.env = env
        self.stdin_text = stdin_text
        self.kill_grace_seconds = kill_grace_seconds
        self.max_line_bytes = max_line_bytes
        self.events = queue.Queue()
        self.proc = None
        self.stop_reason = None
        self._pending_reason = None
        self._lock = threading.Lock()
        self._tail = bytearray()

    def start(self) -> None:
        kwargs = {
            "executable": self.executable,
            "cwd": self.cwd,
            "env": self.env,
            "stdin": subprocess.PIPE if self.stdin_text is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if _POSIX:
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        proc = subprocess.Popen(self.argv, **kwargs)
        with self._lock:
            self.proc = proc
            pending = self._pending_reason
        for stream, kind in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
            threading.Thread(target=self._pump, args=(stream, kind), daemon=True).start()
        if self.stdin_text is not None:
            threading.Thread(target=self._feed_stdin, daemon=True).start()
        if pending:
            self.terminate(pending)

    def _pump(self, stream, kind: str) -> None:
        try:
            while True:
                line = _read_line(stream, self.max_line_bytes)
                if line is None:
                    break
                if kind == "stderr":
                    self._tail += line + b"\n"
                    overflow = len(self._tail) - STDERR_TAIL_BYTES
                    if overflow > 0:
                        del self._tail[:overflow]
                self.events.put((kind, line.decode("utf-8", "replace")))
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            self.events.put(("eof", kind))

    def _feed_stdin(self) -> None:
        pipe = self.proc.stdin
        try:
            pipe.write(self.stdin_text.encode("utf-8", "replace"))
            pipe.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def stderr_tail(self) -> str:
        return bytes(self._tail).decode("utf-8", "replace").rstrip("\n")

    def _signal(self, sig) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            if _POSIX:
                os.killpg(proc.pid, sig)
            elif sig == _SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def request_stop(self, reason: str) -> bool:
        with self._lock:
            if self.proc is None:
                self._pending_reason = self._pending_reason or reason
                return True
        if self.proc.poll() is not None:
            return False
        self.terminate(reason)
        return True

    def terminate(self, reason: str) -> bool:
        with self._lock:
            if self.stop_reason is not None:
                return False
            self.stop_reason = reason
        threading.Thread(target=self._kill_sequence, daemon=True).start()
        return True

    def _kill_sequence(self) -> None:
        self._signal(signal.SIGTERM)
        deadline = time.monotonic() + self.kill_grace_seconds
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return
            time.sleep(0.05)
        if self.proc.poll() is None:
            self._signal(_SIGKILL)

    def iter_output(self, deadline: float):
        """产出 (kind, text) 直到进程退出；超时则终止进程组。"""
        eof_count = 0
        exited_at = None
        while True:
            now = time.monotonic()
            if exited_at is None and self.proc.poll() is not None:
                exited_at = now
                if _POSIX:
                    self._signal(_SIGKILL)  # 清理进程组里残留的子进程
            if exited_at is not None:
                if eof_count >= 2 or now - exited_at >= EXIT_DRAIN_SECONDS:
                    break
            elif now >= deadline:
                self.terminate("timeout")
            try:
                kind, text = self.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if kind == "eof":
                eof_count += 1
                continue
            yield kind, text
        while True:
            try:
                kind, text = self.events.get_nowait()
            except queue.Empty:
                break
            if kind != "eof":
                yield kind, text

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


class _LocalAuthSession:
    def __init__(self, *, session_id: str, argv: list[str], executable: str, home: str, env: dict[str, str], timeout_seconds: float, kill_grace_seconds: float):
        self.session_id = session_id
        self.argv = argv
        self.executable = executable
        self.home = home
        self.env = env
        self.timeout_seconds = timeout_seconds
        self.kill_grace_seconds = kill_grace_seconds
        self.proc = None
        self.status = "running"
        self.return_code: int | None = None
        self.error = ""
        self.stop_reason: str | None = None
        self.started_at = time.monotonic()
        self.finished_at: float | None = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._output = ""
        self._base_offset = 0

    def start(self) -> int:
        kwargs: dict = {
            "executable": self.executable,
            "cwd": self.home,
            "env": self.env,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if _POSIX:
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self.proc = subprocess.Popen(self.argv, **kwargs)
        threading.Thread(target=self._pump_output, daemon=True).start()
        threading.Thread(target=self._watch_process, daemon=True).start()
        return self.proc.pid

    def _pump_output(self) -> None:
        stream = self.proc.stdout
        fd = stream.fileno()
        try:
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace")
                with self._lock:
                    self._output += text
                    overflow = len(self._output) - LOCAL_AUTH_MAX_OUTPUT_CHARS
                    if overflow > 0:
                        self._output = self._output[overflow:]
                        self._base_offset += overflow
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _signal(self, sig) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            if _POSIX:
                os.killpg(proc.pid, sig)
            elif sig == _SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _kill_sequence(self) -> None:
        self._signal(signal.SIGTERM)
        deadline = time.monotonic() + self.kill_grace_seconds
        while time.monotonic() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                return
            time.sleep(0.05)
        if self.proc is not None and self.proc.poll() is None:
            self._signal(_SIGKILL)

    def terminate(self, reason: str) -> bool:
        with self._lock:
            if self.status != "running" or self.stop_reason is not None:
                return False
            self.stop_reason = reason
        threading.Thread(target=self._kill_sequence, daemon=True).start()
        return True

    def _watch_process(self) -> None:
        deadline = self.started_at + self.timeout_seconds
        while self.proc.poll() is None:
            if time.monotonic() >= deadline:
                self.terminate("timeout")
                break
            time.sleep(0.1)
        return_code = self.proc.poll()
        if return_code is None:
            try:
                return_code = self.proc.wait(timeout=self.kill_grace_seconds + 1)
            except subprocess.TimeoutExpired:
                self._signal(_SIGKILL)
                return_code = self.proc.poll()
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except (OSError, ValueError):
                pass
        with self._lock:
            self.return_code = return_code if return_code is not None else -1
            if self.stop_reason == "timeout":
                self.status = "timeout"
                self.error = f"登录超时（{self.timeout_seconds:g} 秒）"
            elif self.stop_reason in ("cancelled", "shutdown"):
                self.status = "cancelled"
                self.error = "登录已取消"
            elif self.return_code == 0:
                self.status = "succeeded"
                self.error = ""
            else:
                self.status = "failed"
                self.error = f"登录进程退出（退出码 {self.return_code}）"
            self.finished_at = time.monotonic()

    def write_input(self, data: str) -> None:
        with self._lock:
            if self.status != "running":
                raise TransportError("登录会话已结束，无法发送输入", status_code=409)
        encoded = data.encode("utf-8")
        if len(encoded) > LOCAL_AUTH_MAX_INPUT_BYTES:
            raise TransportError(f"输入内容不能超过 {LOCAL_AUTH_MAX_INPUT_BYTES} 字节", status_code=400)
        with self._write_lock:
            pipe = self.proc.stdin if self.proc is not None else None
            if pipe is None:
                raise TransportError("登录会话输入管道已关闭", status_code=409)
            try:
                pipe.write(encoded)
                pipe.flush()
            except (OSError, ValueError) as exc:
                raise TransportError(f"写入登录会话失败：{exc}", status_code=409) from exc

    def snapshot(self, offset: int = 0) -> dict:
        with self._lock:
            clean_offset = max(0, int(offset or 0))
            total_end = self._base_offset + len(self._output)
            relative = max(0, clean_offset - self._base_offset)
            chunk = self._output[relative:]
            return {
                "session_id": self.session_id,
                "status": self.status,
                "output_chunk": chunk,
                "next_offset": total_end,
                "return_code": self.return_code,
                "error": self.error,
            }

    def is_expired(self, now: float) -> bool:
        with self._lock:
            return self.finished_at is not None and (now - self.finished_at) >= LOCAL_AUTH_RETENTION_SECONDS


def _validate_timeout(value, default: float) -> float:
    if value is None:
        return float(default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise TransportError("timeout_seconds 必须是正数", status_code=400)
    return float(value)


def _validate_dir(value, label: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise TransportError(f"{label} 必须是非空字符串", status_code=400)
    if not os.path.isabs(value):
        raise TransportError(f"{label} 必须是绝对路径", status_code=400)
    return value


class LocalTransport(Transport):
    def __init__(
        self,
        *,
        path: str | None = None,
        allowed_executables=None,
        kill_grace_seconds: float = KILL_GRACE_SECONDS,
        max_line_bytes: int = MAX_LINE_BYTES,
        max_concurrency: int = LOCAL_MAX_CONCURRENCY,
    ):
        if max_concurrency < 1:
            raise TransportError("max_concurrency 必须大于 0", status_code=400)
        self.path = path if path is not None else (os.environ.get("PATH") or os.defpath)
        self.allowed_executables = None if allowed_executables is None else tuple(allowed_executables)
        self.kill_grace_seconds = kill_grace_seconds
        self.max_line_bytes = max_line_bytes
        self.max_concurrency = max_concurrency

    # ------------------------------------------------------------------ 公共接口

    def health(self) -> dict:
        with _registry_lock:
            active = len(_active_runs)
        return {
            "status": "ok",
            "version": "local",
            "active_runs": active,
            "max_concurrency": self.max_concurrency,
        }

    def start_auth_session(
        self,
        *,
        session_id: str,
        argv: list[str],
        home: str,
        env: dict[str, str],
        timeout_seconds: int = LOCAL_AUTH_DEFAULT_TIMEOUT_SECONDS,
        use_pty: bool = True,
    ) -> dict:
        session_key = str(session_id).strip()
        if not session_key:
            raise TransportError("session_id 不能为空", status_code=400)
        argv = validate_argv(argv)
        clean_env = validate_env(env)
        if "BROWSER" in clean_env:
            raise TransportError("认证会话禁止设置环境变量：BROWSER", status_code=400)
        home = _validate_dir(home, "home")
        timeout = min(_validate_timeout(timeout_seconds, LOCAL_AUTH_DEFAULT_TIMEOUT_SECONDS), float(LOCAL_AUTH_MAX_TIMEOUT_SECONDS))
        executable = self._resolve_executable(argv[0])
        if executable is None:
            raise TransportError(f"找不到可执行文件：{argv[0]}", status_code=400)
        self._prepare_dirs(home, home)
        auth_env = self._build_env(home, clean_env)
        auth_env["NO_OPEN_BROWSER"] = "1"
        auth_env["NO_BROWSER"] = "true"
        if _POSIX:
            auth_env["BROWSER"] = "/bin/true"
            auth_env["TERM"] = "xterm-256color"
        home_real = os.path.realpath(home)
        with _auth_lock:
            now = time.monotonic()
            expired = [key for key, item in _auth_sessions.items() if item.is_expired(now)]
            for key in expired:
                del _auth_sessions[key]
            if session_key in _auth_sessions:
                raise TransportError(f"登录会话 {session_key} 已存在", status_code=409)
            active_sessions = [item for item in _auth_sessions.values() if item.status == "running"]
            if len(active_sessions) >= LOCAL_AUTH_MAX_CONCURRENCY:
                raise TransportBusy(f"本地登录会话并发已满（最多 {LOCAL_AUTH_MAX_CONCURRENCY} 个）", status_code=429)
            for existing in active_sessions:
                if os.path.realpath(existing.home) == home_real:
                    raise TransportError("该 Agent 已有进行中的登录会话，请先完成或取消后再试", status_code=409)
            session = _LocalAuthSession(
                session_id=session_key,
                argv=argv,
                executable=executable,
                home=home,
                env=auth_env,
                timeout_seconds=timeout,
                kill_grace_seconds=self.kill_grace_seconds,
            )
            _auth_sessions[session_key] = session
        try:
            pid = session.start()
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            with _auth_lock:
                if _auth_sessions.get(session_key) is session:
                    del _auth_sessions[session_key]
            raise TransportError(f"启动登录进程失败：{exc}") from exc
        return {"session_id": session_key, "status": "running", "pid": pid}

    def poll_auth_session(self, session_id: str, *, offset: int = 0) -> dict:
        with _auth_lock:
            session = _auth_sessions.get(str(session_id))
        if session is None:
            raise TransportError("登录会话不存在或已过期", status_code=404)
        return session.snapshot(offset)

    def send_auth_input(self, session_id: str, *, data: str) -> dict:
        with _auth_lock:
            session = _auth_sessions.get(str(session_id))
        if session is None:
            raise TransportError("登录会话不存在或已过期", status_code=404)
        session.write_input(str(data))
        return {"ok": True}

    def cancel_auth_session(self, session_id: str) -> bool:
        with _auth_lock:
            session = _auth_sessions.get(str(session_id))
        if session is None:
            return False
        return session.terminate("cancelled")

    def run(self, *, run_id, argv, stdin, cwd, home, env, timeout_seconds, temp_files=None) -> Iterator[dict]:
        run_key = str(run_id)
        argv = validate_argv(argv)
        clean_env = validate_env(env)
        clean_temp_files = validate_temp_files(temp_files)
        if stdin is not None and not isinstance(stdin, str):
            raise TransportError("stdin 必须是字符串或 None", status_code=400)
        cwd = _validate_dir(cwd, "cwd")
        home = _validate_dir(home, "home")
        timeout = _validate_timeout(timeout_seconds, DEFAULT_RUN_TIMEOUT_SECONDS)
        executable = self._resolve_executable(argv[0])
        if executable is None:
            raise TransportError(f"找不到可执行文件：{argv[0]}", status_code=400)
        process = _LocalProcess(
            argv=argv,
            executable=executable,
            cwd=cwd,
            env=self._build_env(home, clean_env),
            stdin_text=stdin,
            kill_grace_seconds=self.kill_grace_seconds,
            max_line_bytes=self.max_line_bytes,
        )
        with _registry_lock:
            if run_key in _active_runs:
                raise TransportError(f"run_id {run_key} 正在运行", status_code=409)
            if len(_active_runs) >= self.max_concurrency:
                raise TransportBusy(f"本地并发已满（最多 {self.max_concurrency} 个）", status_code=429)
            _active_runs[run_key] = process
        temp_dir = None
        try:
            self._prepare_dirs(cwd, home)
            temp_dir = self._prepare_temp_files(cwd, run_key, clean_temp_files)
            try:
                process.start()
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise TransportError(f"启动进程失败：{exc}") from exc
            yield {"type": "started", "pid": process.proc.pid}
            for kind, text in process.iter_output(time.monotonic() + timeout):
                yield {"type": kind, "line": text}
            reason = process.stop_reason
            yield {
                "type": "exit",
                "return_code": process.proc.returncode,
                "timed_out": reason == "timeout",
                "cancelled": reason == "cancelled",
                "stderr_tail": process.stderr_tail(),
            }
        finally:
            if process.is_running():
                process.terminate("closed")
            self._cleanup_temp_files(temp_dir)
            with _registry_lock:
                if _active_runs.get(run_key) is process:
                    del _active_runs[run_key]

    def cancel(self, run_id) -> bool:
        with _registry_lock:
            process = _active_runs.get(str(run_id))
        if process is None:
            return False
        return process.request_stop("cancelled")

    def check(self, *, argv, home, env, timeout_seconds: int = DEFAULT_CHECK_TIMEOUT_SECONDS) -> dict:
        argv = validate_argv(argv)
        clean_env = validate_env(env)
        home = _validate_dir(home, "home")
        timeout = _validate_timeout(timeout_seconds, DEFAULT_CHECK_TIMEOUT_SECONDS)
        executable = self._resolve_executable(argv[0])
        if executable is None:
            return check_result(False, None, error=f"找不到可执行文件：{argv[0]}")
        self._prepare_dirs(home, home)
        process = _LocalProcess(
            argv=argv,
            executable=executable,
            cwd=home,
            env=self._build_env(home, clean_env),
            stdin_text=None,
            kill_grace_seconds=self.kill_grace_seconds,
            max_line_bytes=self.max_line_bytes,
        )
        try:
            process.start()
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return check_result(False, None, error=f"启动进程失败：{exc}")
        outputs = {"stdout": [], "stderr": []}
        sizes = {"stdout": 0, "stderr": 0}
        try:
            for kind, text in process.iter_output(time.monotonic() + timeout):
                if sizes[kind] < CHECK_OUTPUT_LIMIT:
                    piece = text[: CHECK_OUTPUT_LIMIT - sizes[kind]]
                    outputs[kind].append(piece)
                    sizes[kind] += len(piece) + 1
        finally:
            if process.is_running():
                process.terminate("closed")
        return_code = process.proc.returncode
        timed_out = process.stop_reason == "timeout"
        ok = return_code == 0 and not timed_out
        if ok:
            error = ""
        elif timed_out:
            error = f"检测超时（{timeout:g} 秒）"
        else:
            error = f"进程退出码 {return_code}"
        return check_result(ok, return_code, "\n".join(outputs["stdout"]), "\n".join(outputs["stderr"]), error)

    # ------------------------------------------------------------------ 内部

    def _resolve_executable(self, argv0: str):
        has_separator = "/" in argv0 or (os.sep in argv0) or bool(os.altsep and os.altsep in argv0)
        if self.allowed_executables is not None:
            names = {item for item in self.allowed_executables if not os.path.isabs(item)}
            paths = {os.path.normpath(item) for item in self.allowed_executables if os.path.isabs(item)}
            allowed = argv0 in names if not has_separator else os.path.normpath(argv0) in paths
            if not allowed:
                raise TransportError(f"可执行文件不在白名单中：{argv0}", status_code=400)
        if has_separator:
            if not os.path.isabs(argv0):
                raise TransportError("可执行文件必须是名字或绝对路径", status_code=400)
            return argv0 if os.path.isfile(argv0) else None
        return shutil.which(argv0, path=self.path)

    def _build_env(self, home: str, extra: dict) -> dict:
        env = {
            "PATH": self.path,
            "HOME": home,
            "USER": "agent",
            "LOGNAME": "agent",
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
        }
        if _POSIX:
            env["SHELL"] = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
        else:
            for key in _WINDOWS_ENV_KEYS:
                if os.environ.get(key):
                    env[key] = os.environ[key]
            env["USERPROFILE"] = home
        env.update(extra)
        return env

    @staticmethod
    def _prepare_dirs(cwd: str, home: str) -> None:
        try:
            os.makedirs(home, exist_ok=True)
            if _POSIX:
                os.chmod(home, 0o700)
            os.makedirs(cwd, exist_ok=True)
        except OSError as exc:
            raise TransportError(f"无法准备目录：{exc}", status_code=400) from exc

    @staticmethod
    def _prepare_temp_files(cwd: str, run_id: str, temp_files: list[dict[str, str]]) -> str | None:
        if not temp_files:
            return None
        runtime_root = os.path.join(cwd, RUNTIME_TEMP_DIR_NAME)
        run_dir = os.path.join(runtime_root, run_id)
        try:
            os.makedirs(run_dir, exist_ok=True)
            if _POSIX:
                os.chmod(run_dir, 0o700)
            for entry in temp_files:
                target_path = os.path.join(run_dir, *entry["rel_path"].split("/"))
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                with open(target_path, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(entry["content"])
                if _POSIX:
                    os.chmod(target_path, int(entry["mode"], 8))
        except OSError as exc:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise TransportError(f"无法准备临时运行时文件：{exc}", status_code=400) from exc
        return run_dir

    @staticmethod
    def _cleanup_temp_files(run_dir: str | None) -> None:
        if not run_dir:
            return
        shutil.rmtree(run_dir, ignore_errors=True)
        parent_dir = os.path.dirname(run_dir)
        if os.path.basename(parent_dir) == RUNTIME_TEMP_DIR_NAME:
            try:
                os.rmdir(parent_dir)
            except OSError:
                pass
