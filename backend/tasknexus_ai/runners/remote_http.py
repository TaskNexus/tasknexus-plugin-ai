"""RemoteHttpTransport：通过 HTTP 调用独立的 Runner 容器（RUNTIME_CONTRACT.md 第 3 节）。"""

from __future__ import annotations

import json
from typing import Iterator
from urllib.parse import quote

import requests

from .base import (
    DEFAULT_CHECK_TIMEOUT_SECONDS,
    Transport,
    TransportBusy,
    TransportError,
    check_result,
    validate_temp_files,
)

STREAM_CHUNK_BYTES = 64 * 1024
# 单个 NDJSON 事件的上限：4 MiB 的行经 JSON 转义后最多膨胀约 6 倍
MAX_EVENT_BYTES = 32 * 1024 * 1024
# 读超时在请求超时之外的余量：Runner 会在超时后终止进程并发送 exit
READ_TIMEOUT_MARGIN_SECONDS = 60
CANCEL_TIMEOUT_SECONDS = 15


class _Exchange:
    """一次请求的 Session 与 Response，统一关闭。"""

    def __init__(self, session: requests.Session, response: requests.Response):
        self.session = session
        self.response = response

    def close(self) -> None:
        try:
            self.response.close()
        finally:
            self.session.close()


class RemoteHttpTransport(Transport):
    def __init__(self, runner_url: str, runner_token: str, connect_timeout: float = 10):
        if not runner_url or not str(runner_url).strip():
            raise TransportError("未配置 Runner 地址（runner_url）")
        self.runner_url = str(runner_url).strip().rstrip("/")
        self.runner_token = runner_token or ""
        self.connect_timeout = connect_timeout

    # ------------------------------------------------------------------ 公共接口

    def health(self) -> dict:
        exchange = self._request("GET", "/health", None, read_timeout=self.connect_timeout)
        try:
            self._raise_for_status(exchange.response)
            return self._json(exchange.response)
        finally:
            exchange.close()

    def check(self, *, argv, home, env, timeout_seconds: int = DEFAULT_CHECK_TIMEOUT_SECONDS) -> dict:
        payload = {"argv": list(argv), "home": home, "env": dict(env or {}), "timeout_seconds": timeout_seconds}
        exchange = self._request("POST", "/check", payload, read_timeout=float(timeout_seconds) + 30)
        try:
            self._raise_for_status(exchange.response)
            data = self._json(exchange.response)
        finally:
            exchange.close()
        return check_result(
            bool(data.get("ok")),
            data.get("return_code"),
            str(data.get("stdout") or ""),
            str(data.get("stderr") or ""),
            str(data.get("error") or ""),
        )

    def run(self, *, run_id, argv, stdin, cwd, home, env, timeout_seconds, temp_files=None) -> Iterator[dict]:
        clean_temp_files = validate_temp_files(temp_files)
        payload = {
            "run_id": str(run_id),
            "argv": list(argv),
            "stdin": stdin,
            "cwd": cwd,
            "home": home,
            "env": dict(env or {}),
            "timeout_seconds": timeout_seconds,
        }
        if clean_temp_files:
            payload["temp_files"] = clean_temp_files
        read_timeout = float(timeout_seconds) + READ_TIMEOUT_MARGIN_SECONDS
        exchange = self._request("POST", "/run", payload, read_timeout=read_timeout, stream=True)
        try:
            self._raise_for_status(exchange.response)
            saw_exit = False
            try:
                for event in self._iter_ndjson(exchange.response):
                    yield event
                    if event.get("type") == "exit":
                        saw_exit = True
                        break
            except (requests.RequestException, OSError) as exc:
                raise TransportError(f"读取 Runner 输出中断：{exc}") from exc
            if not saw_exit:
                raise TransportError("Runner 连接中断：未收到 exit 事件")
        finally:
            # 提前关闭（调用方停止迭代或关闭生成器）会断开连接，Runner 随即终止进程组
            exchange.close()

    def cancel(self, run_id) -> bool:
        path = f"/runs/{quote(str(run_id), safe='')}/cancel"
        exchange = self._request("POST", path, {}, read_timeout=CANCEL_TIMEOUT_SECONDS)
        try:
            self._raise_for_status(exchange.response)
            return bool(self._json(exchange.response).get("cancelled"))
        finally:
            exchange.close()

    def start_auth_session(
        self,
        *,
        session_id: str,
        argv: list[str],
        home: str,
        env: dict[str, str],
        timeout_seconds: int = 300,
        use_pty: bool = True,
    ) -> dict:
        payload = {
            "session_id": str(session_id),
            "argv": list(argv),
            "home": home,
            "env": dict(env or {}),
            "timeout_seconds": timeout_seconds,
            "use_pty": bool(use_pty),
        }
        exchange = self._request("POST", "/auth/sessions", payload, read_timeout=30.0)
        try:
            self._raise_for_status(exchange.response)
            return self._json(exchange.response)
        finally:
            exchange.close()

    def poll_auth_session(self, session_id: str, *, offset: int = 0) -> dict:
        clean_offset = max(0, int(offset or 0))
        path = f"/auth/sessions/{quote(str(session_id), safe='')}?offset={clean_offset}"
        exchange = self._request("GET", path, None, read_timeout=15.0)
        try:
            self._raise_for_status(exchange.response)
            return self._json(exchange.response)
        finally:
            exchange.close()

    def send_auth_input(self, session_id: str, *, data: str) -> dict:
        path = f"/auth/sessions/{quote(str(session_id), safe='')}/input"
        exchange = self._request("POST", path, {"data": str(data)}, read_timeout=15.0)
        try:
            self._raise_for_status(exchange.response)
            return self._json(exchange.response)
        finally:
            exchange.close()

    def cancel_auth_session(self, session_id: str) -> bool:
        path = f"/auth/sessions/{quote(str(session_id), safe='')}/cancel"
        exchange = self._request("POST", path, {}, read_timeout=CANCEL_TIMEOUT_SECONDS)
        try:
            self._raise_for_status(exchange.response)
            return bool(self._json(exchange.response).get("cancelled"))
        finally:
            exchange.close()

    # ------------------------------------------------------------------ 内部

    def _request(self, method: str, path: str, payload, *, read_timeout: float, stream: bool = False) -> _Exchange:
        session = requests.Session()
        # 不读取 HTTP(S)_PROXY 等环境变量：Runner 在 Docker 内网，走代理必然失败
        session.trust_env = False
        headers = {"Authorization": f"Bearer {self.runner_token}"}
        try:
            response = session.request(
                method,
                self.runner_url + path,
                json=payload,
                headers=headers,
                timeout=(self.connect_timeout, read_timeout),
                stream=stream,
            )
        except requests.RequestException as exc:
            session.close()
            raise TransportError(f"无法连接 Runner（{self.runner_url}）：{exc}") from exc
        return _Exchange(session, response)

    @staticmethod
    def _json(response) -> dict:
        try:
            data = response.json()
        except ValueError as exc:
            raise TransportError("Runner 返回了无法解析的 JSON") from exc
        if not isinstance(data, dict):
            raise TransportError("Runner 返回的 JSON 不是对象")
        return data

    @staticmethod
    def _server_error_text(response) -> str:
        try:
            data = response.json()
            if isinstance(data, dict) and data.get("error"):
                return str(data["error"])
        except ValueError:
            pass
        try:
            return (response.text or "").strip()[:500]
        except (requests.RequestException, OSError):
            return ""

    def _raise_for_status(self, response) -> None:
        status = response.status_code
        if status == 200:
            return
        detail = self._server_error_text(response)
        if status in (401, 403):
            raise TransportError(f"Runner 鉴权失败（HTTP {status}），请检查 runner_token", status_code=status)
        if status == 429:
            raise TransportBusy(f"Runner 并发已满：{detail}" if detail else "Runner 并发已满", status_code=status)
        if status >= 500:
            raise TransportError(f"Runner 内部错误（HTTP {status}）：{detail}", status_code=status)
        raise TransportError(f"Runner 拒绝请求（HTTP {status}）：{detail}", status_code=status)

    @staticmethod
    def _iter_ndjson(response) -> Iterator[dict]:
        buffer = bytearray()
        scan_from = 0
        for chunk in response.iter_content(chunk_size=STREAM_CHUNK_BYTES):
            if not chunk:
                continue
            buffer += chunk
            while True:
                index = buffer.find(b"\n", scan_from)
                if index < 0:
                    scan_from = len(buffer)
                    break
                line = bytes(buffer[:index])
                del buffer[: index + 1]
                scan_from = 0
                if line.strip():
                    yield _parse_event(line)
            if len(buffer) > MAX_EVENT_BYTES:
                raise TransportError("Runner 返回的单个事件过大")
        if buffer.strip():
            yield _parse_event(bytes(buffer))


def _parse_event(line: bytes) -> dict:
    try:
        event = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise TransportError("Runner 返回了无法解析的事件") from exc
    if not isinstance(event, dict) or "type" not in event:
        raise TransportError("Runner 返回的事件格式不正确")
    return event
