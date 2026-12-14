# AI Agent 运行时契约（底座 2.0.0）

本文件是底座插件、Runner、厂商插件、前端之间的唯一契约。修改任何一项都要同步修改本文件。

## 1. 厂商插件 Provider 契约

厂商插件只依赖标准库和 `plugin_system.base`，不导入底座代码。
在 `get_services()` 中返回 `{"ai.provider.<key>": Provider()}`，Provider 为无状态对象，鸭子类型：

```python
class Provider:
    def get_metadata(self) -> dict: ...
    def create_parse_state(self) -> dict: ...
    def resolve_presets(self, presets: dict) -> dict: ...
    def build_command(self, request: dict) -> dict: ...        # {"argv": [...], "stdin": str | None}
    def parse_stdout_line(self, line: str, state: dict) -> list[dict]: ...
    def finalize(self, return_code: int, stderr_text: str, state: dict) -> list[dict]: ...
    def build_version_command(self, executable: str) -> list[str]: ...
    def build_list_models_command(self, executable: str) -> list[str] | None: ...
    def parse_models_output(self, stdout: str, stderr: str = "") -> list[str]: ...
    def list_models(self, request: dict) -> list[str]: ...
    # 以下认证方法均为可选鸭子类型，支持浏览器登录的厂商按需实现
    def build_auth_login_command(self, executable: str, login_options: dict | None = None) -> dict: ...
    def parse_auth_output(self, output: str) -> dict: ...
    def build_auth_status_command(self, executable: str) -> list[str] | None: ...
    def parse_auth_status(self, return_code: int, stdout: str, stderr: str) -> dict: ...
    def build_auth_logout_command(self, executable: str) -> list[str] | None: ...
```

### get_metadata()

```json
{
  "provider": "claude",
  "display_name": "Claude Code",
  "icon": "icon-[ri--claude-line]",
  "default_executable": "claude",
  "supports_native_session": true,
  "supports_model_override": true,
  "supports_dynamic_mcp": true,
  "supports_dynamic_models": true,
  "supported_presets": {
    "execution_mode": ["read_only", "workspace_edit", "auto"]
  },
  "suggested_models": ["sonnet", "opus"],
  "credential_fields": [
    {"key": "ANTHROPIC_API_KEY", "label": "API Key", "type": "secret", "placeholder": "sk-ant-...", "description": "..."},
    {"key": "ANTHROPIC_BASE_URL", "label": "API Base URL", "type": "url", "placeholder": "https://api.anthropic.com", "description": "..."}
  ],
  "secret_env_keys": ["ANTHROPIC_API_KEY"],
  "auth": {
    "modes": ["api_key", "browser_oauth"],
    "default_mode": "api_key",
    "browser_login": {
      "supported": true,
      "flow": "browser_code",
      "label": "Anthropic 账号浏览器登录",
      "description": "...",
      "input_placeholder": "粘贴浏览器返回的授权码",
      "supports_status": true,
      "supports_logout": true,
      "options": []
    }
  },
  "option_fields": [
    {
      "key": "permission_mode",
      "label": "权限模式",
      "type": "select",
      "scope": "runtime",
      "choices": [{"value": "default", "label": "默认"}, {"value": "bypassPermissions", "label": "跳过所有确认"}],
      "default": "default",
      "dangerous_values": ["bypassPermissions"],
      "description": "..."
    },
    {"key": "full_auto", "label": "...", "type": "bool", "scope": "runtime", "default": false, "dangerous": true}
  ]
}
```

- `type`：`bool` / `select` / `string`。
- `auth`（可选）：声明厂商支持的认证模式（`modes` 属于 `browser_oauth` / `api_key` / `adc`；`default_mode` 为推荐默认模式）以及 `browser_login` 能力（`flow` 属于 `browser_code` / `browser_poll` / `device_code`；`options` 可声明登录前可选项，格式同 `select`/`text` 字段）。未声明 `auth` 时底座默认视为仅支持 `api_key`。
- `scope`：`agent`（通道级，仅允许在全局配置中修改，如模型提供方路由）或 `runtime`（默认，运行期可控，全局与项目配置仅作为默认值，所有具 `agent.run` 权限的调用方可按次覆写）。
- `supported_presets`：声明厂商支持的跨厂商标准预设（`execution_mode`: `read_only` / `workspace_edit` / `auto`；`reasoning_effort`: `low` / `medium` / `high` / `max`），底座通过 `resolve_presets(presets)` 将标准预设映射为厂商原生 `runtime` 选项。
- 危险判定：`dangerous: true` 表示该字段取非默认值即高权限；`dangerous_values` 表示取这些值时高权限。安全底线由 Runner Linux Landlock 会话沙箱隔离兜底，前端对高权限选项做视觉提醒但不阻断调用方选择。

### build_command(request)

`request` 字段：

| 字段 | 说明 |
| :-- | :-- |
| `prompt` | 用户输入（字符串） |
| `executable` | 可执行文件（全局配置，默认 `default_executable`） |
| `model` | 模型，可为空字符串 |
| `native_session_id` | 续聊时的原生会话 ID，首轮为空字符串 |
| `extra_args` | 全局配置的额外参数（list[str]），追加在厂商参数之后、prompt 之前 |
| `options` | 合并后的运行选项（全局默认 < 项目 `default_options` < 标准预设 < 本次调用原生 `runtime` 选项） |
| `mcp_servers` | 可选，本次运行动态挂载的 HTTP MCP 列表（`[{"name","transport":"http","url","headers"}]`） |
| `runtime_dir` | 可选，Runner 临时运行时目录（`<cwd>/.tn_runtime/<run_id>`），供 `temp_files` 引用 |

返回 `{"argv": [...], "stdin": str | None, "env"?: dict[str, str], "temp_files"?: list[dict]}`：

- **prompt 默认通过 stdin 传入**，`stdin` 为 prompt 文本。
- 若 CLI 不支持 stdin，必须把 prompt 放在 `--` 之后，`stdin` 为 `None`。
- `argv[0]` 必须是 `request["executable"]`。
- 选项值非法或 `extra_args` 类型错误时抛 `ValueError`，底座把该运行置为 failed 并显示错误信息。
- `cwd`、`env`、`HOME` 由底座处理，厂商不参与。

### 事件（parse_stdout_line / finalize 的返回值）

| type | 字段 | 说明 |
| :-- | :-- | :-- |
| `session` | `native_session_id` | 原生会话 ID，可多次出现，底座取第一次 |
| `delta` | `text` | 助手正文增量 |
| `thought` | `text` | 思考增量 |
| `tool_call` | `id`, `name`, `input`（任意 JSON） | 工具调用 |
| `tool_result` | `id`, `output`（字符串）, `is_error`（bool） | 工具结果 |
| `message` | `text` | 最后一段回答（如 Claude `result`、Codex 最后一条 agent_message）。底座的助手正文以拼接全部 `delta` 为准，只有没有任何 `delta` 时才用它 |
| `usage` | `input_tokens`, `output_tokens`, `cache_read_tokens`, `cost_usd`, `duration_ms`（均可缺省） | 用量。`input_tokens` 是全部输入（含缓存写入与命中），`cache_read_tokens` 是其中缓存命中的部分 |
| `error` | `message` | 错误 |

- 无法解析的行返回 `[]`，不要抛异常。
- `finalize` 在进程退出后调用：返回码非 0 且没有产生过 `error` 时，应返回一个 `error`，内容取 `stderr_text` 末尾。

## 2. Transport 接口（底座 `tasknexus_ai/runners/`）

```python
class TransportError(Exception): ...          # 连接失败、401、5xx 等
class TransportBusy(TransportError): ...      # 429，并发已满

class Transport:
    def health(self) -> dict: ...
    def check(self, *, argv: list[str], home: str, env: dict[str, str], timeout_seconds: int = 20) -> dict: ...
        # -> {"ok": bool, "return_code": int | None, "stdout": str, "stderr": str, "error": str}
    def run(self, *, run_id: str, argv: list[str], stdin: str | None, cwd: str, home: str,
            env: dict[str, str], timeout_seconds: int) -> Iterator[dict]: ...
        # 逐个产出第 3 节的 Runner 事件
    def cancel(self, run_id: str) -> bool: ...
    def start_auth_session(self, *, session_id: str, argv: list[str], home: str, env: dict[str, str],
                           timeout_seconds: int = 300, use_pty: bool = True) -> dict: ...
    def poll_auth_session(self, session_id: str, *, offset: int = 0) -> dict: ...
    def send_auth_input(self, session_id: str, *, data: str) -> dict: ...
    def cancel_auth_session(self, session_id: str) -> bool: ...

def get_transport(execution_config: dict) -> Transport  # mode: remote_runner（默认）/ local
```

- `RemoteHttpTransport(runner_url, runner_token, connect_timeout=10)`：用 `requests` 流式读取 NDJSON。
- `LocalTransport(max_concurrency=2)`：开发用，在当前进程用 `subprocess` 执行，语义与 Runner 一致（stdin、进程组、超时、环境变量白名单、默认并发上限 `LOCAL_MAX_CONCURRENCY=2`，可通过 `execution.max_concurrency` 透传覆盖）。在 gevent worker 里也要能用。

## 3. Runner HTTP 协议

所有接口都要求 `Authorization: Bearer <RUNNER_TOKEN>`，否则 401。

### POST /run

请求：

```json
{"run_id": "123", "argv": ["claude", "-p", "--output-format", "stream-json"], "stdin": "hello",
 "cwd": "/data/workspaces/1", "home": "/data/home/claude-main", "env": {"ANTHROPIC_API_KEY": "..."},
 "temp_files": [{"rel_path": "mcp.json", "content": "...", "mode": "0600"}],
 "timeout_seconds": 1800}
```

- `temp_files`（可选，最多 32 个文件、总计 ≤ 2 MiB）：仅写入 `<cwd>/.tn_runtime/<run_id>/` 下（禁止 `..` 与绝对路径），退出后由 Runner 自动清理，不入日志。

错误（进程启动前，返回 JSON）：400 校验失败（可执行文件不在白名单、路径不在白名单、env 键被禁止）、409 `run_id` 正在运行、429 并发已满。

成功：`200`，`Content-Type: application/x-ndjson`，每行一个 JSON：

```json
{"type": "started", "pid": 4321}
{"type": "stdout", "line": "..."}
{"type": "stderr", "line": "..."}
{"type": "exit", "return_code": 0, "timed_out": false, "cancelled": false, "stderr_tail": "..."}
{"type": "error", "message": "..."}
```

- `stdout` 每行去掉行尾换行；单行上限 4 MiB，超出截断。
- `exit` 一定是最后一行（除非连接异常）。`timed_out` / `cancelled` 表示由 Runner 终止。
- 客户端断开连接时，Runner 终止整个进程组。

### POST /runs/<run_id>/cancel

`{"cancelled": true}`；没有该运行时 `{"cancelled": false}`（仍为 200）。

### POST /check

请求 `{"argv": [...], "home": "...", "env": {...}, "timeout_seconds": 20}`，返回 `{"ok": bool, "return_code": int|null, "stdout": "...", "stderr": "...", "error": ""}`。cwd 用 home。

### GET /health

`{"status": "ok", "version": "2.0.0", "active_runs": 0, "max_concurrency": 4}`。

### 交互式认证会话（/auth/sessions）

供管理员在 Web 控制台完成浏览器 OAuth / 设备码登录，会话池独立于 `/run`，默认最大并发 8，同一 `home` 同时仅允许 1 个活跃登录会话（冲突返回 409），单会话最长 600 秒，结束后保留 120 秒供轮询读取终态。子进程在 Linux 下通过 `pty.openpty()` 启动（并对从端 PTY 路径追加 Landlock 读写权限与 `TIOCSCTTY`），环境强制注入 `NO_OPEN_BROWSER=1`、`NO_BROWSER=true`、`BROWSER=/bin/true`（禁止调用方覆写 `BROWSER`）。

- `POST /auth/sessions`：请求 `{"session_id": "...", "argv": [...], "home": "/data/home/<id>", "env": {...}, "timeout_seconds": 300, "use_pty": true}`，返回 `200 {"session_id", "status": "running", "pid"}`。
- `GET /auth/sessions/<session_id>?offset=<n>`：返回 `{"session_id", "status": "running|succeeded|failed|cancelled|timeout", "output_chunk": "...", "next_offset": 128, "return_code": null, "error": ""}`。
- `POST /auth/sessions/<session_id>/input`：请求 `{"data": "<code>\n"}`（上限 4 KiB），写入 PTY / stdin，返回 `{"ok": true}`。
- `POST /auth/sessions/<session_id>/cancel`：终止登录进程组并返回 `{"cancelled": true|false}`。

### Runner 安全规则

| 环境变量 | 默认 | 说明 |
| :-- | :-- | :-- |
| `RUNNER_TOKEN` | 无（必填，空则拒绝启动） | Bearer Token |
| `RUNNER_BIND` | `0.0.0.0:8790` | 监听地址（compose 不映射端口） |
| `RUNNER_ALLOWED_EXECUTABLES` | `claude,codex,gemini,cursor-agent,kiro-cli,codebuddy,dsh,agy` | `argv[0]` 必须是其中的名字（在固定 PATH 中解析）或其中的绝对路径 |
| `RUNNER_ALLOWED_WORKDIRS` | `/data/workspaces` | cwd 必须在其下（`os.path.realpath` 后校验），不存在则创建 |
| `RUNNER_ALLOWED_HOMES` | `/data/home` | home 必须在其下，不存在则创建，权限 700 |
| `RUNNER_MAX_CONCURRENCY` | `4` | 超过返回 429 |
| `RUNNER_MAX_TIMEOUT_SECONDS` | `7200` | 请求超时取较小值 |
| `RUNNER_RUN_AS_UID` / `RUNNER_RUN_AS_GID` | `10001` / `10001` | CLI 以该用户运行；服务非 root 时不切换并打印警告 |
| `RUNNER_PATH` | `/usr/local/bin:/usr/bin:/bin` | CLI 的 PATH，请求不能覆盖 |
| `RUNNER_ENABLE_PATH_ISOLATION` | `true` | 开启 Linux Landlock 按次路径隔离（内核不支持时 fail-closed，退出码 `125`）；设 `false` 可显式关闭 |
| `RUNNER_LANDLOCK_RO_PATHS` | 空 | 额外追加到 Landlock 只读白名单的绝对路径列表（逗号分隔） |
| `RUNNER_LANDLOCK_RW_PATHS` | 空 | 额外追加到 Landlock 读写白名单的绝对路径列表（逗号分隔） |

- CLI 环境从空白构造：`PATH=RUNNER_PATH`、`HOME=home`、`TMPDIR=TMP=TEMP=cwd`、`USER`/`LOGNAME=agent`、`LANG=C.UTF-8`、`TERM=dumb`、`NO_COLOR=1`，再合并请求 `env`。
- 请求 `env` 禁止的键（400）：`PATH`、`HOME`、`USER`、`LOGNAME`、`SHELL`、`TMPDIR`、`TMP`、`TEMP`、`NODE_OPTIONS`、`NODE_PATH`、`PYTHONPATH`、`PYTHONHOME`、`PYTHONSTARTUP`、`BASH_ENV`、`ENV`、`PROMPT_COMMAND`、`IFS`、`GIT_SSH_COMMAND`、`_TN_LANDLOCK_CONFIG`，以及 `LD_*`、`DYLD_*` 前缀。键必须匹配 `^[A-Z_][A-Z0-9_]*$`。
- 开启路径隔离时，子进程通过 `/opt/runner/landlock_exec.py` 施加 Linux Landlock V1 规则后 `execve` 到目标 CLI：仅允许读写本次 `home`、`cwd` 与基础 `/dev/*` 设备，只读系统目录与 CLI 安装目录（不包含 `/opt/runner`），拒绝跨 Agent `home` 与跨项目 `cwd` 访问。
- `/data/workspaces` 根目录属主为 `root:root 755`（只读），允许 `cwd` 等于根目录但 CLI 无写权限；项目级工作目录为其下子目录。
- 进程以新会话启动（`start_new_session=True`），终止时先 SIGTERM 整个进程组，5 秒后 SIGKILL。

## 4. 底座 Web / 外部 API

`/api/stream/` 前缀由 nginx / vite 转发到 daphne。

### 对象

Agent（有效配置，不含密钥）：

```json
{"id": "claude-main", "name": "Claude", "provider": "claude", "provider_display_name": "Claude Code",
 "icon": "...", "available": true, "unavailable_reason": "", "default_model": "sonnet",
 "available_models": ["sonnet", "opus"], "supports_native_session": true, "supports_model_override": true,
 "supports_dynamic_mcp": true, "supported_presets": {"execution_mode": ["read_only", "workspace_edit", "auto"]},
 "runtime_option_fields": [...], "default_options": {"permission_mode": "default"}}
```

Session：

```json
{"id": 1, "project_id": 3, "agent_id": "claude-main", "provider": "claude", "title": "...", "source": "web",
 "model": "sonnet", "native_session_id": "uuid", "legacy": false,
 "active_run_id": 9, "external_session_key": "", "context_attachments": {}, "created_at": "...", "updated_at": "..."}
```

`legacy=true` 表示 1.x 的旧会话（没有 `agent_id`），只读。

Message：`{"id", "role": "user|assistant|system|tool|error", "content", "metadata", "created_at"}`。
助手消息 `metadata`：`{"run_id", "tool_calls": [{"id","name","input","output","is_error"}], "thoughts": "...", "usage": {...}, "native_session_id": "..."}`。

Run：

```json
{"id": 9, "session_id": 1, "project_id": 3, "agent_id": "claude-main", "provider": "claude", "model": "sonnet",
 "source": "web", "quota_pool": "user", "options": {"permission_mode": "plan"},
 "status": "queued|running|succeeded|failed|cancelled|timeout", "cancel_requested": false,
 "exit_code": null, "error": "", "usage": {}, "last_seq": 12, "assistant_message_id": null,
 "created_at": "...", "started_at": null, "finished_at": null}
```

### Web（JWT）

| 方法与路径 | 说明 |
| :-- | :-- |
| `GET /api/chat/projects/` | `[{"id","name","default_agent_id","agents":[Agent]}]`，只含有 `agent.chat` 权限的项目 |
| `GET /api/chat/sessions/?project_id=` | `[Session]`（仅含当前用户的 `source="web"` 对话会话） |
| `GET /api/chat/<id>/messages/` | `[Message]`（仅限自己的 `source="web"` 会话） |
| `PATCH /api/chat/<id>/session/` `{"title"}`、`DELETE` | 改名 / 删除（仅限自己的 `source="web"` 会话） |
| `POST /api/chat/runs/` | `{"project_id","agent_id","prompt","session_id"?,"model"?,"execution_mode"?,"reasoning_effort"?,"options"?,"timeout_seconds"?,"mcp_servers"?,"context_attachments"?}` → 201 `{"run": Run, "session": Session}` |
| `GET /api/chat/runs/<id>/` | Run |
| `POST /api/chat/runs/<id>/cancel/` | Run |
| `GET /api/stream/ai/runs/<id>/events/?after=<seq>` | SSE，见下 |
| `GET /api/ai/providers/` | `[metadata + {"enabled": true}]` |
| `GET /api/ai/agents/?project_id=` | `[Agent]` |
| `POST /api/ai/agents/check/` `{"agent_id","project_id"?}` | `{"ok","version","error","runner"?,"vpn"?,"auth_status"?}`；不带 project_id 需要 `platform.plugin_manage` |
| `POST /api/ai/runners/health/` `{"runner"?}` | 管理员检测默认或扩展 Runner 连通性与 VPN 状态（需要 `platform.plugin_manage`） |
| `POST /api/ai/agents/auth/status/` `{"agent_id"}` | 管理员查询 Agent API Key 配置态与 Runner HOME CLI 登录态（需要 `platform.plugin_manage`） |
| `POST /api/ai/agents/auth/logout/` `{"agent_id"}` | 管理员清理 Agent Runner HOME 中的 CLI 登录态（需要 `platform.plugin_manage`） |
| `POST /api/ai/agents/auth/login/start/` `{"agent_id","login_options"?}` | 管理员启动交互式浏览器登录会话（需要 `platform.plugin_manage`） |
| `GET /api/ai/agents/auth/login/<session_id>/?offset=` | 管理员轮询登录会话状态、增量输出及解析出的授权链接/设备码 |
| `POST /api/ai/agents/auth/login/<session_id>/input/` `{"data"}` | 管理员向登录会话发送授权码或交互输入 |
| `POST /api/ai/agents/auth/login/<session_id>/cancel/` | 管理员取消运行中的登录会话 |

错误统一 `{"error": "中文说明", "code": "..."}`：400 `invalid`、403 `forbidden`、404 `not_found`、409 `session_busy`、429 `concurrency_limit`、503 `provider_unavailable`。

### SSE 格式

```
id: 5
event: delta
data: {"seq": 5, "type": "delta", "payload": {"text": "..."}}

: keepalive

event: done
data: {"run": Run}
```

- `id` 为事件 seq，断线后用 `Last-Event-ID` 头或 `?after=` 续传。
- 运行已结束时先补发剩余事件，再发 `done` 并关闭。
- 事件类型：第 1 节的全部类型，外加底座的 `status`（`{"status": "running"}`）。

### 外部（PAT，JWT 返回 401）

| 方法与路径 | 说明 |
| :-- | :-- |
| `GET /api/public/ai/agents/?project_id=<id>` | `[Agent]`（`project_id` 必填，缺失返回 400） |
| `POST /api/public/ai/runs/` | `{"project_id","agent_id"?,"prompt","session_id"? \| "external_session_key"? \| "native_session_id"?,"model"?,"execution_mode"?,"reasoning_effort"?,"options"?,"timeout_seconds"?,"mcp_servers"?,"context_attachments"?}` → 201 `{"run","session"}` |
| `GET /api/public/ai/runs/<id>/` | Run |
| `POST /api/public/ai/runs/<id>/cancel/` | Run |
| `GET /api/public/ai/sessions/?project_id=` | `[Session]` |
| `GET /api/public/ai/sessions/<id>/`、`DELETE` | `Session + {"messages": [Message]}` |
| `GET /api/stream/public/ai/runs/<id>/events/` | SSE |
| `POST /api/stream/public/ai/invoke/` | 同 runs 入参外加 `wait_seconds`（默认 60，≤100）；结束 200 `{"run","session","message": Message}`，超时 202 `{"run","session"}` |

## 5. 配置结构（序列化后，密钥为 `***`）

全局：

```json
{
  "execution": {"mode": "remote_runner", "runner_url": "http://ai-agent-runner:8790", "runner_token": "***",
                "runners": {}, "default_timeout_seconds": 1800, "max_timeout_seconds": 7200,
                "max_concurrency": 4, "max_runs_per_user": 2, "max_automation_concurrency": 8},
  "agents": [{"id": "claude-main", "name": "Claude", "provider": "claude", "enabled": true, "runner": "",
              "executable": "", "default_model": "", "available_models": [], "home_dir": "",
              "timeout_seconds": 0, "extra_args": [], "env": {},
              "credentials": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
              "secret_env": {"ANTHROPIC_API_KEY": "***"},
              "options": {}}]
}
```

- `executable` 空 = 厂商默认；`home_dir` 空 = `/data/home/<agent_id>`；`timeout_seconds` 0 = 默认值。
- 底座不再提供工作区配置；Runner 内部自动为每个会话分配隔离沙箱目录 `<sandbox_root>/p_<project_id>/s_<session_id>`（由 Runner 挂载与 Landlock 隔离兜底）。

项目：

```json
{"inherit_global_agents": true, "bound_agent_ids": [], "default_agent_id": "",
 "agent_overrides": {"claude-main": {"default_model": "opus", "timeout_seconds": 600,
                                       "default_options": {"permission_mode": "acceptEdits"},
                                       "credentials": {"ANTHROPIC_BASE_URL": "https://proxy.example.com"},
                                       "secret_env": {"ANTHROPIC_API_KEY": "***"}}}}
```

- `default_model` 必须在 `available_models` 内（`available_models` 为空时不限制，但一律拒绝 `-` 开头或含控制字符的模型名）。
- `timeout_seconds` 不能超过 `max_timeout_seconds`。
- `default_options` 仅允许 `scope="runtime"` 的运行期选项，不允许覆写 `scope="agent"` 的通道级选项。
- `credentials`（明文 `url`/`text`/`select`）和 `secret_env`（加密 `secret`）的键必须在厂商 `credential_fields` 声明范围内。
- **原子凭证包隔离**：项目级若配置任意 `url` 类型凭证（自定义 Base URL），必须同时配置至少一个项目级 `secret`（API Key）；只要项目配置了任意 `credentials` 或 `secret_env`，运行时整包替换该 Agent 的全局凭证（不继承全局密钥与全局 `credentials`），且配置自定义 Base URL 时自动将 `home_dir` 隔离为 `<agent_home_dir>/project_<project_id>`。
- 提交 `executable`、`extra_args`、`env`、`options` 等全局字段返回 400；历史遗留的 `working_dir`、`knowledge_dataset_ids`、`knowledge_retrieval_mode` 静默忽略。
- 密钥字段提交 `***` 或 `__TN_SECRET_KEEP__` 表示保留原值，空字符串表示删除。厂商插件临时禁用时允许原样保留或删除既有凭证。
