# AI Agent 运行时契约（底座 3.0.0）

本文件是 AI 底座插件、厂商插件、TaskNexus Agent 与前端之间的唯一契约。修改任何一项都要同步修改本文件。

从 3.0.0 起，平台已彻底移除服务端 AI Runner 与 AI 中转网关。所有 AI CLI 运行、检测、模型探测与交互式登录都在 **TaskNexus Agent**（构建机）本地直连厂商完成（或走构建机本机 `vpn.mihomo` 代理），服务端不再保存或转发 LLM 流量，也不再持有全局/项目级 API Key。

## 1. 厂商插件 Provider 契约

厂商插件只依赖标准库和 `plugin_system.base`，不导入底座代码。
在 `get_services()` 中注册两类服务：

1. `ai.provider.<key>`：无状态 Provider 对象（鸭子类型），负责命令构造与输出解析。
2. `agent.module_provider.ai_<key>`：声明 `ai.<key>` 模块的期望版本（来自厂商插件全局配置 `cli_version`）与制品目录元数据（`npm` / `url` / `offline`），仅对开启 `ai` 功能的构建机下发。

```python
class Provider:
    def get_metadata(self) -> dict: ...
    def create_parse_state(self) -> dict: ...
    def resolve_presets(self, presets: dict) -> dict: ...
    def build_command(self, request: dict) -> dict: ...
    def parse_stdout_line(self, line: str, state: dict) -> list[dict]: ...
    def finalize(self, return_code: int, stderr_text: str, state: dict) -> list[dict]: ...
    def build_version_command(self, executable: str) -> list[str]: ...
    def build_list_models_command(self, executable: str) -> list[str] | None: ...
    def parse_models_output(self, stdout: str, stderr: str = "") -> list[str]: ...
    def build_list_models_http_request(self, env: dict[str, str]) -> dict | None: ...
    def parse_models_http_response(self, body: str) -> list[str]: ...
    # 以下认证方法均为可选鸭子类型，支持浏览器 OAuth 登录的厂商按需实现
    def build_auth_login_command(self, executable: str, login_options: dict | None = None) -> dict: ...
    def parse_auth_output(self, output: str) -> dict: ...
    def build_auth_status_command(self, executable: str) -> list[str] | None: ...
    def parse_auth_status(self, return_code: int, stdout: str, stderr: str) -> dict: ...
    def build_auth_logout_command(self, executable: str) -> list[str] | None: ...
```

AI 底座插件同时注册 `agent.module_provider.ai_runtime`，在全局配置 `execution.node_version` 非空时，为开启 `ai` 功能的构建机提供 `runtime.node`（Node.js 运行时）模块（供 npm 类厂商 CLI 依赖）。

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
- `auth`（可选）：声明厂商支持的认证模式（`browser_oauth` / `api_key` / `adc`）以及 `browser_login` 能力（`flow` 属于 `browser_code` / `browser_poll` / `device_code`）。未声明时默认仅支持 `api_key`。
- `scope`：`agent`（仅允许在全局配置中修改）或 `runtime`（默认，运行期可覆写）。
- `supported_presets`：跨厂商标准预设（`execution_mode`: `read_only` / `workspace_edit` / `auto`；`reasoning_effort`: `low` / `medium` / `high` / `max`）。
- 高权限模式门禁：`execution_mode="auto"`、`dangerous: true` 且为真，或取值在 `dangerous_values` / 内置危险值集合内时，均视为高权限模式。除内部自动化测试调用（`trusted_internal=True` 且 `source="autotest"`）外，其余调用必须要求项目开启 `allow_workspace_dangerous_mode`，否则返回 `403 workspace_dangerous_mode_forbidden`。

### build_command(request)

| 字段 | 说明 |
| :-- | :-- |
| `prompt` | 用户输入（字符串） |
| `executable` | 可执行文件（全局配置，默认 `default_executable`） |
| `model` | 模型，可为空字符串 |
| `native_session_id` | 续聊时的原生会话 ID，首轮为空字符串 |
| `extra_args` | 全局配置的额外参数（`list[str]`），追加在厂商参数之后、prompt 之前 |
| `options` | 合并后的运行选项（全局默认 < 项目 `default_options` < 标准预设 < 本次调用原生 `runtime` 选项） |
| `mcp_servers` | 可选，本次运行动态挂载的 HTTP MCP 列表（`[{"name","transport":"http","url","headers"}]`） |
| `runtime_dir` | 占位符 `__TN_RUNTIME_DIR__`，在构建机 launcher 启动时展开为临时目录 `~/.tasknexus/ai-runtime/run_<run_id>`，退出后立即清理 |

返回 `{"argv": [...], "stdin": str | None, "env"?: dict[str, str], "temp_files"?: list[dict]}`：

- **prompt 默认通过 stdin 传入**；若 CLI 不支持 stdin，必须把 prompt 放在 `--` 之后并将 `stdin` 设为 `None`。
- `argv[0]` 必须是 `request["executable"]`。
- `temp_files` 每项结构为 `{"rel_path": str, "content": str, "mode"?: "0600" | "0644", "scope"?: "runtime" | "workspace"}`：`scope="runtime"`（默认）写入 `runtime_dir` 并在退出后整目录清除；`scope="workspace"` 写入执行工作区（`effective_cwd`）对应相对路径（校验防符号链接穿越，若原文件存在则自动备份），进程退出后无条件删除新建文件、还原原文件并清理本次新建的空父目录。
- 选项值非法时抛 `ValueError`，底座将运行置为 `failed`。
- 平台不再在服务端调用 `provider.list_models()`；模型探测一律在构建机完成，支持两类可选能力：
  - CLI 探测：`build_list_models_command(executable)` + `parse_models_output(stdout, stderr)`。
  - 构建机 HTTP 探测：`build_list_models_http_request(env)` 返回 `{"url", "headers", "timeout_seconds"?}`（密钥通过 `TASKNEXUS_AI_SECRET_*` 下发至构建机执行 `GET` 并遵循构建机代理/VPN）+ `parse_models_http_response(body)`。

### 事件（parse_stdout_line / finalize 的返回值）

| type | 字段 | 说明 |
| :-- | :-- | :-- |
| `session` | `native_session_id` | 原生会话 ID，可多次出现，底座取第一次 |
| `delta` | `text` | 助手正文增量 |
| `thought` | `text` | 思考增量 |
| `tool_call` | `id`, `name`, `input` | 工具调用 |
| `tool_result` | `id`, `output`, `is_error` | 工具结果 |
| `message` | `text` | 最后一段回答；底座正文优先拼接全部 `delta`，无 `delta` 时回退使用 |
| `usage` | `input_tokens`, `output_tokens`, `cache_read_tokens`, `cost_usd`, `duration_ms` | 用量（均可缺省） |
| `error` | `message` | 错误 |

## 2. TaskNexus Agent 执行契约

### 执行目标（`execution_target`）

所有 `AgentRun` 的 `execution_target` 均采用 `client_agent:<client_agent_id>:<workspace_name>` 格式：

- **工作区执行**（如流水线节点开启 `run_in_workspace`）：`workspace_name` 为任务持有的实际工作区名，`cwd_mode="workspace"`，直接在工作区根目录执行。
- **非工作区执行**（Web 对话、`/api/public/ai/*`、未开启工作区的流水线/自动化测试）：`workspace_name="ai-sandbox"`，`cwd_mode="session_sandbox"`，在工作区下为每个会话创建独立目录 `s_<session_id>`。

### 调度与会话固定（`services/scheduler.py`）

1. **显式工作区目标**（仅 `trusted_internal` 允许指定）：校验目标构建机在线、已配置对应厂商 `AiMachineAccount`，且若 `egress="vpn"` 则本机 VPN 健康。
2. **已绑定会话**：`ChatSession.client_agent_id` 在首轮锁定。续聊时固定路由回该构建机，校验其在线、`ai.<provider>` 模块就绪、账号存在、VPN 健康且未达账号 `max_concurrency`；多轮对话期间禁止切换执行目标（`400 execution_target_switch_forbidden`）。
3. **项目 AI 执行 Agent 池**：从项目配置 `execution_agent_ids` 中筛选在线、`ai.<provider>` 模块就绪、已配置对应厂商账号、VPN 健康（若 `egress="vpn"`）的构建机，按当前活跃运行数最少且小于 `account.max_concurrency` 选取（并列取 ID 较小者）。

### 构建机账号（`AiMachineAccount`）

按 `(client_agent_id, provider_key)` 唯一：

- `auth_mode`：`api_key` / `browser_oauth` / `adc`。
  - `api_key` / `adc`：`home_mode="session"`，CLI 使用独立 `HOME=~/.tasknexus/ai-sessions/<workspace>/s_<session_id>`（旧会话 7 天自动清理），密钥仅按次通过环境变量注入，不落盘。
  - `browser_oauth`：`home_mode="provider_auth"`，CLI 使用 `~/.tasknexus/ai-auth/<provider>` 复用该构建机上的本地 OAuth 登录态。
- `egress`：`direct`（默认）或 `vpn`（向本次 CLI 注入 `vpn.egress.proxy_env(agent_id, for_task=False)` 提供的本机回环代理与 `NO_PROXY`）。
- `secret_env_encrypted`：加密存储于数据库；API 返回一律脱敏为 `***`，提交 `***` 或 `__TN_SECRET_KEEP__` 表示保留原值，空字符串表示删除。
- `max_concurrency`：1–64，默认 2。

### 密钥隔离与 Launcher（`ClientAgentTransport`）

`ClientAgentTransport` 通过宿主服务 `client_agent.task_runner.dispatch_streaming_code_task(..., command_label="[ai_cli_run]")` 下发 Python launcher 脚本（宿主在 `command_label == "[ai_cli_run]"` 时跳过任务级 VPN 注入）：

- 所有敏感环境变量（`*_KEY` / `*_TOKEN` / `*_SECRET` / `*_PASSWORD` / `*_AUTH`、`TN_MCP_*`、含 `@` 的代理 URL）、`argv` / `stdin` 中的 `Bearer ` / `tnpat_` 令牌，以及 MCP JSON `headers` 均被抽取为 `TASKNEXUS_AI_SECRET_n` 占位符，随加密 `environment` 通道下发，绝不写入 launcher 脚本文本。
- launcher 在构建机将 `~/.tasknexus/modules/bin` 置于 `PATH` 首位，在内存中展开占位符并从子进程环境剔除 `TASKNEXUS_AI_SECRET_*`，临时文件写入 `~/.tasknexus/ai-runtime/run_<run_id>`（POSIX `0700` / `0600`），进程退出后无条件 `rmtree`。
- 事件通过 stdout 按行输出 `__TN_AI_EVT__ <json>` 帧（`started` / `stdout` / `stderr` / `exit` / `error`）。

### 远程 PTY 登录（`client_agent.auth_sessions`）

管理员发起 OAuth / 设备码登录时，`AgentAuthService` 通过宿主服务 `client_agent.auth_sessions` 在目标构建机上以 `HOME=~/.tasknexus/ai-auth/<provider>` 启动交互式 PTY 会话（每台构建机同一厂商同时仅允许 1 个活跃登录会话，冲突返回 409），通过轮询、发送输入与取消接口完成登录；登录成功后自动探测状态并更新 `AiMachineAccount.status`。

### 环境变量约束

- 普通 `env` 键必须匹配 `^[A-Z_][A-Z0-9_]*$`，禁止 `PATH`、`HOME`、`USER`、`LOGNAME`、`SHELL`、`TMPDIR`、`TMP`、`TEMP`、`NODE_OPTIONS`、`NODE_PATH`、`PYTHONPATH`、`PYTHONHOME`、`PYTHONSTARTUP`、`BASH_ENV`、`ENV`、`PROMPT_COMMAND`、`IFS`、`GIT_SSH_COMMAND`、`_TN_LANDLOCK_CONFIG` 及 `LD_*` / `DYLD_*`。
- Transport 层额外允许小写代理变量 `http_proxy`、`https_proxy`、`all_proxy`、`no_proxy`。

## 3. 底座 Web / 外部 API

`/api/stream/` 前缀由 nginx / vite 转发到 ASGI 服务。

### 对象

Session：

```json
{"id": 1, "project_id": 3, "agent_id": "claude-main", "provider": "claude", "client_agent_id": 5,
 "title": "...", "source": "web", "model": "sonnet", "native_session_id": "uuid", "legacy": false,
 "active_run_id": 9, "external_session_key": "", "context_attachments": {}, "created_at": "...", "updated_at": "..."}
```

`legacy=true` 表示 1.x 旧会话或 2.x 服务端 Runner 遗留会话（`0011` 迁移自动标记），只读。

Run：

```json
{"id": 9, "session_id": 1, "project_id": 3, "agent_id": "claude-main", "provider": "claude", "model": "sonnet",
 "source": "web", "quota_pool": "user", "execution_target": "client_agent:5:ai-sandbox",
 "options": {"permission_mode": "default"}, "status": "queued|running|succeeded|failed|cancelled|timeout",
 "cancel_requested": false, "exit_code": null, "error": "", "usage": {}, "last_seq": 12,
 "assistant_message_id": null, "caller_meta": {}, "created_at": "...", "started_at": null, "finished_at": null}
```

### Web（JWT）

| 方法与路径 | 说明 |
| :-- | :-- |
| `GET /api/chat/projects/` | 含有 `agent.chat` 权限的项目与可用 Agent 列表 |
| `GET /api/chat/sessions/?project_id=` | 当前用户的 `source="web"` 会话列表 |
| `GET /api/chat/<id>/messages/` | 会话消息 |
| `PATCH /api/chat/<id>/session/`、`DELETE` | 改名 / 删除 |
| `POST /api/chat/runs/` | 发起运行，返回 201 `{"run", "session"}` |
| `GET /api/chat/runs/<id>/`、`POST .../cancel/` | 查询 / 取消运行 |
| `GET /api/stream/ai/runs/<id>/events/?after=<seq>` | SSE 事件流 |
| `GET /api/ai/providers/` | 已启用厂商元数据列表 |
| `GET /api/ai/agents/?project_id=` | Agent 列表 |
| `POST /api/ai/agents/check/` | `{"agent_id","project_id"?,"client_agent_id"?}`；全局检测需 `platform.plugin_manage` 且指定 `client_agent_id` |
| `POST /api/ai/agents/models/` | `{"agent_id"?,"provider"?,"project_id"?,"client_agent_id"?,"executable"?}`；通过构建机 CLI 探测模型 |
| `GET /api/ai/machine-accounts/agents/?feature=ai&project_id=` | 列出开启 `ai` 功能的构建机（带 `project_id` 需 `agent.chat`，否则需 `platform.plugin_manage`） |
| `GET /api/ai/machine-accounts/`、`POST` | 列出 / 创建构建机 AI 账号（需 `platform.plugin_manage`） |
| `GET /api/ai/machine-accounts/<id>/`、`PATCH`、`DELETE` | 查看 / 更新 / 删除构建机 AI 账号 |
| `POST /api/ai/machine-accounts/<id>/check/` | 检测构建机 CLI 版本、VPN 与登录状态 |
| `POST /api/ai/machine-accounts/<id>/models/` | 通过构建机 CLI 获取并缓存可用模型列表 |
| `POST /api/ai/agents/auth/status/` | `{"client_agent_id","provider"?,"agent_id"?}` 查询登录状态 |
| `POST /api/ai/agents/auth/logout/` | `{"client_agent_id","provider"?,"agent_id"?}` 执行退出登录 |
| `POST /api/ai/agents/auth/login/start/` | `{"client_agent_id","provider"?,"agent_id"?,"login_options"?}` 启动远程 PTY 登录 |
| `GET /api/ai/agents/auth/login/<session_id>/?offset=` | 轮询登录会话输出与授权链接/设备码 |
| `POST /api/ai/agents/auth/login/<session_id>/input/` | 向登录会话写入授权码或输入（上限 4 KiB） |
| `POST /api/ai/agents/auth/login/<session_id>/cancel/` | 取消登录会话 |
| `GET /api/ai/pipeline-sessions/<session_id>/` 等 | 流水线人工确认节点会话详情、追问、审批与取消 |

### 外部（PAT，JWT 返回 401）

| 方法与路径 | 说明 |
| :-- | :-- |
| `GET /api/public/ai/agents/?project_id=<id>` | 可用 Agent（`project_id` 必填） |
| `POST /api/public/ai/runs/` | 发起运行，返回 201 `{"run", "session"}` |
| `GET /api/public/ai/runs/<id>/`、`POST .../cancel/` | 查询 / 取消运行 |
| `GET /api/public/ai/sessions/?project_id=` | 会话列表 |
| `GET /api/public/ai/sessions/<id>/`、`DELETE` | 会话详情（含消息）/ 删除 |
| `GET /api/stream/public/ai/runs/<id>/events/` | SSE 事件流 |
| `POST /api/stream/public/ai/invoke/` | 同步调用（`wait_seconds` 默认 60，上限 100） |

### 错误码

统一返回 `{"error": "中文说明", "code": "..."}`：

- `400`：`invalid`、`account_missing`、`agent_switch_forbidden`、`execution_target_switch_forbidden`、`workspace_missing`、`site_url_missing`
- `401`：`unauthenticated`
- `403`：`forbidden`、`workspace_dangerous_mode_forbidden`
- `404`：`not_found`
- `409`：`session_busy`、`conflict`
- `429`：`concurrency_limit`
- `503`：`provider_unavailable`、`no_execution_agent`、`agent_offline`、`module_not_ready`、`vpn_unavailable`、`agent_unavailable`

## 4. 配置结构

全局配置（不再保存任何密钥）：

```json
{
  "execution": {
    "node_version": "24.11.0",
    "default_timeout_seconds": 1800,
    "max_timeout_seconds": 7200,
    "max_concurrency": 4,
    "max_runs_per_user": 2,
    "max_automation_concurrency": 8
  },
  "agents": [
    {
      "id": "claude-main",
      "name": "Claude",
      "provider": "claude",
      "enabled": true,
      "executable": "",
      "default_model": "",
      "available_models": [],
      "timeout_seconds": 0,
      "extra_args": [],
      "env": {},
      "options": {}
    }
  ]
}
```

保存全局配置时，`AiGlobalConfigHandler.after_save` 自动触发所有在线且开启 `ai` 功能的构建机同步期望模块状态。

项目配置（不再保存任何密钥）：

```json
{
  "inherit_global_agents": true,
  "bound_agent_ids": [],
  "default_agent_id": "",
  "execution_agent_ids": [1, 2],
  "allow_workspace_dangerous_mode": false,
  "agent_overrides": {
    "claude-main": {
      "default_model": "opus",
      "timeout_seconds": 600,
      "default_options": {"permission_mode": "acceptEdits"}
    }
  }
}
```

- `execution_agent_ids`：项目非工作区 AI 调用的 TaskNexus Agent 执行池（构建机 ID 列表）。
- `allow_workspace_dangerous_mode`：是否允许该项目在构建机上使用高权限模式（默认 `false`）。
- 历史遗留的 `working_dir`、`knowledge_dataset_ids`、`knowledge_retrieval_mode`、`credentials`、`secret_env` 字段在 `agent_overrides` 中静默忽略。
